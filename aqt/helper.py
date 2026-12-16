#!/usr/bin/env python
#
# Copyright (C) 2019-2026 Hiroshi Miura <miurahr@linux.com>
#               2021-2023 David Dalcino
#               2023 Alberto Mardegan
#               2025 Alexandre 'Kidev' Poumaroux
#               2025 Arnaud de Mouhy
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of
# this software and associated documentation files (the "Software"), to deal in
# the Software without restriction, including without limitation the rights to
# use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
# the Software, and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
# FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
# COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
# IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
# CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
import ast
import atexit
import binascii
import hashlib
import logging.config
import multiprocessing
import os
import platform
import posixpath
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import deque
from configparser import ConfigParser
from configparser import Error as ConfigParserError
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from logging import Handler, getLogger
from logging.handlers import QueueListener
from pathlib import Path
from threading import Event, Lock, Thread, local
from typing import (
    Any,
    Callable,
    ContextManager,
    Deque,
    Dict,
    Generator,
    Iterator,
    List,
    Mapping,
    MutableMapping,
    NamedTuple,
    Optional,
    Set,
    TextIO,
    Tuple,
    Union,
)
from urllib.parse import urlparse
from xml.etree.ElementTree import Element

import humanize
import requests
import requests.adapters
from bs4 import BeautifulSoup
from defusedxml import ElementTree

from aqt.exceptions import (
    ArchiveChecksumError,
    ArchiveConnectionError,
    ArchiveDownloadError,
    ArchiveListError,
    ChecksumDownloadFailure,
    FileNotOnServer,
)


def get_os_name() -> str:
    system = sys.platform.lower()
    if system == "darwin":
        return "mac"
    if system == "linux":
        return "linux"
    if system in ("windows", "win32"):  # Accept both windows and win32
        return "windows"
    raise ValueError(f"Unsupported operating system: {system}")


def get_os_arch() -> str:
    """
    Returns a simplified os-arch string for the current system
    """
    os_name = get_os_name()

    machine = platform.machine().lower()
    if machine in ["x86_64", "amd64"]:
        arch = "x64"
    elif machine in ["arm64", "aarch64"]:
        arch = "arm64"
    else:
        arch = "x64"  # Default to x64 for unknown architectures

    return f"{os_name}-{arch}"


def get_qt_local_folder_path() -> Path:
    os_name = get_os_name()
    if os_name == "windows":
        appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
        return Path(appdata) / "Qt"
    if os_name == "mac":
        return Path.home() / "Library" / "Application Support" / "Qt"
    return Path.home() / ".local" / "share" / "Qt"


def get_qt_account_path() -> Path:
    return get_qt_local_folder_path() / "qtaccount.ini"


def get_qt_installers() -> dict[str, str]:
    """
    Extracts Qt installer information from {Settings.baseurl}/official_releases/online_installers/
    Maps OS types and architectures to their respective installer filenames
    Returns:
        dict: Mapping of OS identifiers to installer filenames with appropriate aliases
    """
    url = f"{Settings.baseurl}/official_releases/online_installers/"

    try:
        response = requests.get(url, timeout=Settings.response_timeout)
        response.raise_for_status()
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        raise ArchiveConnectionError(f"Failed to fetch Qt installer listing from {url}: {e}") from e
    except requests.exceptions.RequestException as e:
        raise ArchiveDownloadError(f"Failed to fetch Qt installer listing from {url}: {e}") from e

    soup = BeautifulSoup(response.text, "html.parser")
    installers = {}
    os_types = ["windows", "linux", "mac"]

    for link in soup.find_all("a"):
        filename = link.text.strip()

        if "Parent Directory" in filename or not any(ext in filename.lower() for ext in [".exe", ".dmg", ".run"]):
            continue

        for os_type in os_types:
            if os_type.lower() in filename.lower():
                # Found an OS match, now look for architecture
                if "arm64" in filename.lower():
                    installers[f"{os_type}-arm64"] = filename
                elif "x64" in filename.lower():
                    installers[f"{os_type}-x64"] = filename
                elif "universal" in filename.lower():
                    installers[f"{os_type}-arm64"] = filename
                    installers[f"{os_type}-x64"] = filename

    return installers


def get_qt_installer_name() -> str:
    installer_dict = get_qt_installers()
    osarch = get_os_arch()
    try:
        return installer_dict[osarch]
    except KeyError as e:
        raise ArchiveListError(
            f"No Qt installer found for {osarch} at {Settings.baseurl}/official_releases/online_installers/"
        ) from e


def get_qt_installer_path() -> Path:
    return get_qt_local_folder_path() / get_qt_installer_name()


def get_default_local_cache_path() -> Path:
    os_name = get_os_name()
    if os_name == "windows":
        appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
        return Path(appdata) / "aqt" / "cache"
    if os_name == "mac":
        return Path.home() / "Library" / "Application Support" / "aqt" / "cache"
    return Path.home() / ".local" / "share" / "aqt" / "cache"


def _get_meta(url: str) -> requests.Response:
    return requests.get(url + ".meta4", timeout=(Settings.connection_timeout, Settings.response_timeout))


def _check_content_type(ct: str) -> bool:
    candidate = ["application/metalink4+xml", "text/plain"]
    return any(ct.startswith(t) for t in candidate)


# Each thread keeps one session for the small files it fetches, so that one connection to a server
# serves them all, without a new TLS handshake for each Updates.xml and checksum
_lookup_sessions = local()


def _lookup_session() -> requests.Session:
    """Returns this thread's session for small files, made anew when the retry settings change."""
    key = (os.getpid(), Settings.max_retries_on_connection_error, Settings.backoff_factor)
    cached: Optional[Tuple[Any, requests.Session]] = getattr(_lookup_sessions, "cached", None)
    if cached is not None and cached[0] == key:
        return cached[1]
    if cached is not None:
        cached[1].close()
    session = requests.Session()
    retries = requests.adapters.Retry(total=Settings.max_retries_on_connection_error, backoff_factor=Settings.backoff_factor)
    adapter = requests.adapters.HTTPAdapter(max_retries=retries)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    _lookup_sessions.cached = (key, session)
    return session


def getUrl(url: str, timeout: Tuple[float, float], expected_hash: Optional[bytes] = None) -> str:
    """
    Gets a file from `url` via HTTP GET.

    No caller should call this function without providing an expected_hash, unless
    the caller is `get_hash`, which cannot know what the expected hash should be.
    """
    logger = getLogger("aqt.helper")
    if Settings.hash_algorithm not in ("sha256", "sha1", "md5"):
        raise ArchiveChecksumError(f"Unknown hash algorithm: {Settings.hash_algorithm}.\nPlease check settings.ini")
    session = _lookup_session()
    try:
        r = session.get(url, allow_redirects=False, timeout=timeout)
        num_redirects = 0
        while 300 < r.status_code < 309 and num_redirects < 10:
            num_redirects += 1
            logger.debug("Asked to redirect({}) to: {}".format(r.status_code, r.headers["Location"]))
            newurl = altlink(r.url, r.headers["Location"])
            logger.info("Redirected: {}".format(urlparse(newurl).hostname))
            r = session.get(newurl, stream=True, timeout=timeout)
        if r.status_code != 200:
            r.close()
            msg = f"Failed to retrieve file at {url}\nServer response code: {r.status_code}, reason: {r.reason}"
            # A mirror that Qt's server sent us to may only lack the file for now; Qt's server does not
            raise (FileNotOnServer if r.status_code in (404, 410) and num_redirects == 0 else ArchiveDownloadError)(msg)
        content: bytes = r.content
    except (
        ConnectionResetError,
        requests.exceptions.ConnectionError,
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.Timeout,
    ) as e:
        raise ArchiveConnectionError(f"Failure to connect to {url}: {type(e).__name__}") from e
    filename = url.split("/")[-1]
    actual_hash = hashlib.new(Settings.hash_algorithm, content, usedforsecurity=False).digest()
    if expected_hash is not None and expected_hash != actual_hash:
        raise ArchiveChecksumError(
            f"Downloaded file {filename} is corrupted! Detect checksum error.\n"
            f"Expect {expected_hash.hex()}: {url}\n"
            f"Actual {actual_hash.hex()}: {filename}"
        )
    return r.text


class ConnectionBudget:
    """
    The connections one install may have open for downloading at once, shared by its workers.

    A download takes as many connections as it will use, and gives them back when it is done. A
    small archive takes one, so several of them download side by side; a large one takes them
    all, so it downloads alone. A line that drops then costs the one large archive under way, or
    a few small ones, and a server never gets more connections than these. Downloads are served
    in the order they ask, so a large one is not kept waiting by small ones that come after it.

    `condition` and `state` are a condition variable and a dict that the workers share, such as
    those of a multiprocessing manager.
    """

    def __init__(self, condition: Any, state: MutableMapping[str, int], connections: int) -> None:
        self._condition = condition
        self._state = state
        state.update(free=connections, asked=0, served=0)

    @contextmanager
    def take(self, connections: int) -> Iterator[None]:
        with self._condition:
            turn = self._state["asked"]
            self._state["asked"] = turn + 1
            self._condition.wait_for(lambda: self._state["served"] == turn and self._state["free"] >= connections)
            self._state["free"] -= connections
            self._state["served"] = turn + 1
            self._condition.notify_all()
        try:
            yield
        finally:
            with self._condition:
                self._state["free"] += connections
                self._condition.notify_all()


# The budget this process downloads within, when it is a worker of an install
_connection_budget: Optional[ConnectionBudget] = None


def share_connection_budget(budget: ConnectionBudget) -> None:
    """Makes this process download within `budget`, which it shares with the other workers of the same install."""
    global _connection_budget
    _connection_budget = budget


def _connections(count: int) -> ContextManager[None]:
    """Takes `count` connections of the install's budget for as long as the context lasts."""
    return _connection_budget.take(count) if _connection_budget is not None else nullcontext()


def downloadBinaryFile(url: str, out: Path, hash_algo: str, exp: Optional[bytes], timeout: Tuple[float, float]) -> None:
    with ExitStack() as held:
        # One connection to find out the file's size, which is all a small file needs
        held.enter_context(_connections(1))
        _download_binary_file(url, out, hash_algo, exp, timeout, held)


def _download_binary_file(
    url: str, out: Path, hash_algo: str, exp: Optional[bytes], timeout: Tuple[float, float], held: ExitStack
) -> None:
    logger = getLogger("aqt.helper")
    filename = Path(url).name
    with requests.sessions.Session() as session:
        retries = requests.adapters.Retry(
            total=Settings.max_retries_on_connection_error, backoff_factor=Settings.backoff_factor
        )
        adapter = requests.adapters.HTTPAdapter(max_retries=retries)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        # The file's address from Qt's repository folder on, which is the same on every server
        path = url[len(_server_of(url)) :] if _server_of(url) != url else ""
        best_first = _servers_known_best_first() if path else []
        try:
            r = None
            if best_first and best_first[0] + path != url:
                # A server is known to be the best: ask it for the file, without the way round Qt's server
                r = _answer_of_known_server(session, best_first[0] + path, timeout)
            if r is None:
                r = session.get(url, allow_redirects=False, stream=True, timeout=timeout)
                if 300 < r.status_code < 309:
                    logger.debug("Asked to redirect({}) to: {}".format(r.status_code, r.headers["Location"]))
                    newurl = altlink(r.url, r.headers["Location"])
                    if _has_failed(newurl):
                        newurl = next((m for m in _other_mirrors(url, newurl) if not _has_failed(m)), newurl)
                    logger.info("Redirected: {}".format(urlparse(newurl).hostname))
                    r = session.get(newurl, stream=True, timeout=timeout)
        except requests.exceptions.ConnectionError as e:
            raise ArchiveConnectionError(f"Connection error: {e.args}") from e
        except requests.exceptions.Timeout as e:
            raise ArchiveConnectionError(f"Connection timeout: {e.args}") from e
        if r.status_code != 200 and r.url != url:
            r = _answer_of_another_mirror(session, url, r, timeout)
        if r.status_code != 200:
            # An error page is no archive: saving it would only fail the checksum later.
            # No server delivered, so the caller may try a fallback one.
            raise ArchiveConnectionError(
                f"Failed to download {filename} from {urlparse(r.url).hostname}\n"
                f"Server response code: {r.status_code}, reason: {r.reason}"
            )
        hash = hashlib.new(hash_algo, usedforsecurity=False)
        size = int(r.headers.get("Content-Length") or 0)
        connections = min(Settings.connections, size // BYTES_PER_RANGE)
        _remove_abandoned_parts(out)
        part = out.with_name(f"{out.name}.{os.getpid()}-{uuid.uuid4().hex[:12]}.part")
        try:
            if connections > 1 and r.headers.get("Accept-Ranges", "").lower() == "bytes":
                # Large enough to be worth several connections, and the server hands out ranges of it:
                # give the one connection back, and wait for as many as the file is worth
                r.close()
                held.close()
                held.enter_context(_connections(connections))
                servers = [r.url]
                if best_first and path:
                    # The servers known already, to go on with should this one fail
                    servers += [server + path for server in best_first if server + path != r.url]
                elif r.url != url:
                    # Qt's server sent us to a mirror, so it has a list of the others too, to test
                    servers += _other_mirrors(url, r.url)[: Settings.max_mirrors_tested - 1]
                # A file that has all of the install's connections may open more, since no other is downloading
                most = Settings.max_connections if connections == Settings.connections else connections
                senders = _download_in_ranges(servers, part, size, connections, timeout, most)
                with open(part, "rb") as fd:
                    for chunk in iter(lambda: fd.read(1 << 20), b""):
                        hash.update(chunk)
            else:
                senders = [r.url] if r.url else []
                try:
                    with open(part, "wb") as fd:
                        for chunk in r.iter_content(chunk_size=1 << 20):
                            fd.write(chunk)
                            hash.update(chunk)
                        fd.flush()
                except requests.exceptions.ReadTimeout as e:
                    raise ArchiveConnectionError(f"Read timeout: {e.args}") from e
                except (requests.exceptions.RequestException, ConnectionError, TimeoutError) as e:
                    # The connection broke in the middle of the file, so the caller may try another server
                    raise ArchiveConnectionError(f"Connection to {urlparse(r.url).hostname} broke: {e}") from e
                except OSError:
                    # Such as a full disk, which the caller reports as such
                    raise
                except Exception as e:
                    raise ArchiveDownloadError(f"Download of {filename} has error: {e}") from e
            if exp is not None and hash.digest() != exp:
                # The next attempt goes to another server, not to the one that sent a broken file
                for sender in senders:
                    if _server_of(sender) != sender:
                        _servers_known[_server_of(sender)] = ServerFacts(0.0, 0.0)
                raise ArchiveChecksumError(
                    f"Downloaded file {filename} is corrupted! Detect checksum error.\n"
                    f"Expect {exp.hex()}: {url}\n"
                    f"Actual {hash.digest().hex()}: {out.name}"
                )
            _put_in_place(part, out, hash_algo, exp)
        finally:
            with suppress(OSError):
                part.unlink(missing_ok=True)


def _put_in_place(part: Path, out: Path, hash_algo: str, exp: Optional[bytes]) -> None:
    """
    Moves a finished download from `part` to `out` in one step, so that another run that shares
    the archive folder never sees `out` half written. Where `out` cannot be replaced, as on Windows
    while another run has it open, the file there serves when it has the right checksum: that run
    downloaded the same archive first.
    """
    for wait in (0.1, 0.2, 0.4, 0.8, 1.6, None):
        try:
            os.replace(part, out)
            return
        except PermissionError:
            try:
                if exp is not None and file_has_hash(out, hash_algo, exp):
                    return
            except PermissionError:
                pass  # The scanner holds the file there too
            if wait is None:
                raise
            # A virus scanner may hold a file it just saw written for a moment
            time.sleep(wait)


# A download in progress writes to its part file all the time, so one nobody wrote to for this long
# was left by a run that was killed, which no `finally` of it could clean up
ABANDONED_PART_AGE = 3600


def _remove_abandoned_parts(out: Path) -> None:
    """Deletes the part files of earlier downloads of `out` that a killed run left in its folder."""
    with suppress(OSError):
        for name in os.listdir(out.parent):
            if name.startswith(out.name + ".") and name.endswith(".part"):
                with suppress(OSError):
                    path = out.parent / name
                    if time.time() - path.stat().st_mtime > ABANDONED_PART_AGE:
                        path.unlink()


def _has_failed(url: str) -> bool:
    """Tells whether the server of the file at `url` is known to have failed during this install."""
    facts = _servers_known.get(_server_of(url))
    return facts is not None and facts.bandwidth == 0


# What one connection asks a mirror for at a time. A file gets one connection for each such range
# it holds, so a file under two of them is downloaded over a single connection: a new connection
# takes several round trips to the server before its first byte arrives, and then starts slowly,
# which costs more than it gains unless megabytes are left for it to fetch. Measured on a 1 Gbit
# line: an archive under some 10 MB gains nothing from more connections, and one of 26 MB comes
# in 2.1 s where a single connection takes 3.6 s.
BYTES_PER_RANGE = 4 * 1024 * 1024
# The first range a connection asks for when the servers are tested: enough bytes for a new
# connection to get past its slow start and show the server's bandwidth
BYTES_PER_TEST = 2 * 1024 * 1024
# The servers are tested only for a file large enough that the tests are a quarter of it at most
TESTS_SHARE_OF_FILE = 0.25
# Two servers count as equally fast when the slower one has this share of the faster one's
# bandwidth; the one that answers sooner is then the better one
SHARE_OF_BANDWIDTH_TO_COUNT_AS_EQUAL = 0.9
# A server that takes longer than this many seconds to answer a request is picked only when all do
SECONDS_TO_ANSWER_AT_MOST = 1.0
# A server that sends nothing for this many seconds, in the middle of a range or before its
# answer begins, is left for the next best one
SECONDS_OF_SILENCE_AT_MOST = 4.0
# A server in use is judged by this many of its latest ranges
RANGES_PER_JUDGEMENT = 8
# A server in use is left for the next best one once it has slowed down so much that the next
# best one, going by the tests, would deliver this much more
SHARE_OF_NEXT_BEST_TO_STAY = 0.75
# Where Qt's files begin on Qt's own server and on every mirror: what follows this folder's
# name in a file's address is the same on all of them
REPOSITORY_FOLDER = "online/qtsdkrepository/"
# A download that has all of the install's connections opens more while the line and the server
# keep up: one for every so many megabits a second it delivers above the first few
MEGABITS_PER_EXTRA_CONNECTION = 50
MEGABITS_BEFORE_EXTRA_CONNECTIONS = 8
# A download's speed is what it has delivered since it began, over this many seconds at least:
# ranges arrive in bursts, and a shorter look takes a burst for speed. A connection is added at
# most every so often, so that each one's effect shows before the next.
SECONDS_OF_SPEED_AT_LEAST = 1.0
SECONDS_BETWEEN_EXTRA_CONNECTIONS = 0.5
# A connection asks a server for a range this many times before it leaves the server, and more
# often when the server is the last one left, since leaving that one ends the download. It waits
# before each new attempt, twice as long each time, up to SECONDS_OF_SILENCE_AT_MOST.
RANGE_ATTEMPTS_PER_SERVER = 3
RANGE_ATTEMPTS_ON_THE_LAST_SERVER = 6
SECONDS_BEFORE_ANOTHER_ATTEMPT = 0.5
# Answers that asking again does not change, so a connection leaves the server at once: every
# client error but 408 Request Timeout and 429 Too Many Requests
FINAL_ANSWERS = frozenset(range(400, 500)) - {408, 429}


class _RangeRefused(ArchiveConnectionError):
    """A server's error answer to a request for a range."""

    def __init__(self, *args, status_code: int = 0, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.status_code = status_code


def _seconds_before_attempt(failures: int) -> float:
    """The seconds a connection waits before it asks a server again after `failures` failures in a row."""
    return min(SECONDS_BEFORE_ANOTHER_ATTEMPT * 2.0 ** (failures - 1), SECONDS_OF_SILENCE_AT_MOST)


class ServerFacts(NamedTuple):
    """What is known of a server."""

    # The bytes a second that one connection to it delivered; 0 for a server that failed
    bandwidth: float
    # The seconds it took to answer a request
    latency: float
    # The most connections it took at once before it refused another; 0 while it has refused none
    connections: int = 0


# What is known of each server, by the address of its copy of Qt's files. Every download that
# follows goes to the best one at once, whatever the file's size. The processes of one install
# share this.
_servers_known: MutableMapping[str, ServerFacts] = {}


def share_servers_known(known: MutableMapping[str, ServerFacts]) -> None:
    """Makes `known` what this process knows of the servers, so that it learns from the other
    processes of the same install and they from it."""
    global _servers_known
    _servers_known = known


def _server_of(url: str) -> str:
    """Returns the address of the server's copy of Qt's files for a file's `url` there, which is
    the `url` itself for a file outside Qt's repository."""
    at = url.find("/" + REPOSITORY_FOLDER)
    return url[: at + 1] if at >= 0 else url


def _servers_known_best_first() -> List[str]:
    """Returns the servers known to deliver, the best one first."""
    known = dict(_servers_known.items())
    servers = [server for server, facts in known.items() if facts.bandwidth > 0]
    best_first = []
    while servers:
        best_first.append(_best_server(servers, known))
        servers.remove(best_first[-1])
    return best_first


def _best_server(servers: List[str], known: Mapping[str, ServerFacts]) -> str:
    """
    Returns the best of `servers` by what is `known` of them, a bandwidth and a latency each:
    the one with the most bandwidth, or, among those that count as equally fast as it, the one
    that answers soonest. A server that takes too long to answer counts only when all of them do.
    With nothing known of any, returns the first.
    """
    tested = [server for server in servers if server in known]
    if not tested:
        return servers[0]
    prompt = [server for server in tested if known[server].latency <= SECONDS_TO_ANSWER_AT_MOST] or tested
    most = max(known[server].bandwidth for server in prompt)
    equal = [server for server in prompt if known[server].bandwidth >= SHARE_OF_BANDWIDTH_TO_COUNT_AS_EQUAL * most]
    return min(equal, key=lambda server: known[server].latency)


def _other_mirrors(url: str, chosen: str) -> List[str]:
    """
    Returns the mirrors that Qt's server lists for the file at `url`, in its order of preference,
    without the one it `chosen` and without blacklisted ones. Qt's server answers a request for
    `url` + ".meta4" with a metalink file, which names every mirror that has the file. Returns an
    empty list when the server has no such list.
    """
    try:
        m = _get_meta(url)
        if getattr(m, "status_code", 200) != 200 or not _check_content_type(m.headers.get("content-type", "")):
            return []
        listed: Dict[int, str] = {}
        for f in ElementTree.fromstring(m.text).iter("{urn:ietf:params:xml:ns:metalink}file"):
            for u in f.iter("{urn:ietf:params:xml:ns:metalink}url"):
                listed[int(u.attrib["priority"])] = u.text
    except Exception:
        return []
    scheme = urlparse(chosen).scheme
    return [
        mirror
        for mirror in (listed[priority] for priority in sorted(listed))
        if mirror != chosen
        and urlparse(mirror).scheme == scheme
        and not any(mirror.startswith(b) for b in Settings.blacklist)
    ]


def _answer_of_known_server(
    session: requests.Session, url: str, timeout: Tuple[float, float]
) -> Optional[requests.Response]:
    """
    Asks a server that is known to be the best for the file at `url` on it. Returns its answer,
    or None when it does not deliver the file. A server that cannot be reached is known as failed
    from then on, so that no download of this install asks it again.
    """
    try:
        r = session.get(url, stream=True, timeout=timeout)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
        _servers_known[_server_of(url)] = ServerFacts(0.0, 0.0)
        return None
    if r.status_code != 200:
        r.close()
        return None
    return r


def _answer_of_another_mirror(
    session: requests.Session, url: str, refused: requests.Response, timeout: Tuple[float, float]
) -> requests.Response:
    """
    Qt's server sent the download of `url` on to a mirror, which `refused` it with an error answer,
    such as 404 for a file it has not got yet. Asks the next mirrors of the list Qt's server keeps
    for the file, at most `max_mirrors_tested` - 1 of them, and returns the first answer that
    delivers the file, or else the last error answer.
    """
    logger = getLogger("aqt.helper")
    answer = refused
    for mirror in _other_mirrors(url, refused.url)[: Settings.max_mirrors_tested - 1]:
        logger.info(
            f"{urlparse(answer.url).hostname} answered {answer.status_code}. Asking {urlparse(mirror).hostname} instead."
        )
        try:
            attempt = session.get(mirror, stream=True, timeout=timeout)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            continue
        answer.close()
        answer = attempt
        if answer.status_code == 200:
            break
    return answer


def _download_range(
    session: requests.Session, url: str, first: int, last: int, timeout: Tuple[float, float], is_needless: Callable[[], bool]
) -> Optional[Tuple[bytes, float, float]]:
    """
    Asks `url` for the bytes from `first` to `last` of its file. Returns them with the seconds the
    request took in all, and those of them that went by before the server's answer began. Gives up
    and returns None as soon as `is_needless()` says that nobody waits for these bytes any more.
    """
    headers = {"Range": f"bytes={first}-{last}", "Accept-Encoding": "identity"}
    size = last - first + 1
    asked = time.monotonic()
    patience = (timeout[0], min(timeout[1], SECONDS_OF_SILENCE_AT_MOST))
    with session.get(url, headers=headers, stream=True, timeout=patience) as r:
        answered = time.monotonic()
        if r.status_code != 206:
            raise _RangeRefused(
                f"{urlparse(url).hostname} answered a request for a range with {r.status_code}", status_code=r.status_code
            )
        chunks = []
        received = 0
        # Small chunks, so that a slow connection notices soon that it may stop
        for chunk in r.iter_content(chunk_size=1 << 16):
            if is_needless():
                return None
            chunks.append(chunk)
            received += len(chunk)
        ended = time.monotonic()
        if received != size:
            raise ArchiveConnectionError(f"{urlparse(url).hostname} sent {received} of {size} bytes")
        return b"".join(chunks), ended - asked, answered - asked


def _download_in_ranges(
    servers: List[str], out: Path, size: int, connections: int, timeout: Tuple[float, float], most_connections: int = 0
) -> List[str]:
    """
    Downloads a file of `size` bytes into `out` over several connections to the best of `servers`.

    The file is cut into ranges. Each connection takes the next range that nobody has started, asks
    the server for those bytes and hands them over to be written at their place in `out`.

    Which server is best is found out first, for a file large enough, unless this process knows it
    from an earlier download: every connection fetches its first range, a smaller one, from a
    different server, all at once. That shows each server's bandwidth, the bytes a second it
    delivers, and its latency, the time it takes to answer. From then on every connection uses the
    best server alone: the one with the most bandwidth, or the one that answers soonest among
    those about as fast (`_best_server()`). The tests cost no extra time or bytes, since their
    ranges are parts of the file. Without a test, the first server is used, which Qt's server chose.

    While a server is in use, its pace is watched: what its first ranges delivered to each
    connection is compared with what its latest ranges do. Several connections share a server's
    bandwidth, so a server in use cannot be held against another one's test, which had it alone;
    it is held against itself. Once it has slowed down so much that the next best server, going
    by the tests, would deliver a third more, the connections move over to that server, and the
    one left is not returned to during this download. A server that fails a range, or sends
    nothing for a few seconds, is asked again a few times, after a short wait, and then left the
    same way; the last server left is asked more often, since leaving it ends the download. A
    server that answers that it will not deliver the range, such as with 404, is left at once.
    When no server is left, the download fails with ArchiveConnectionError.

    The download starts with `connections` connections and, given a `most_connections` above
    that, opens more while it is fast enough to be worth them: one for every 50 megabits a second
    it delivers. A connection more only helps where the line and the server have bandwidth to
    spare, and what the download delivers says whether they have. A server that refuses a
    connection more is known from then on to take no more than it has, and stays in use.

    Once every range is started, a connection with nothing left to do takes the range that has been
    under way for the longest, beside the connection that has it, and the first to deliver it wins.
    The download ends when the last range is written, without waiting for a connection that is
    still busy: such a one only holds a network connection, and ends by itself. So a slow test or a
    stalled connection cannot hold up the end of the download.

    The caller checks the finished file against its checksum, as for any download. Returns the
    servers that delivered a part of it.
    """
    logger = getLogger("aqt.helper")
    Range = Tuple[int, int]
    filename = posixpath.basename(urlparse(servers[0]).path)

    def host(server: str) -> str:
        return urlparse(server).netloc

    def megabytes(bandwidth: float) -> str:
        return f"{bandwidth / 1e6:.1f} MB/s"

    shared = dict(_servers_known.items())
    known: Dict[str, ServerFacts] = {
        server: shared[_server_of(server)]
        for server in servers
        if _server_of(server) in shared and shared[_server_of(server)].bandwidth > 0
    }
    left: Set[str] = {server for server in servers if _server_of(server) in shared and server not in known}
    if len(left) == len(servers):
        # Every server failed earlier in this install: asking them again beats giving up at once
        left.clear()
    tested: List[str] = []
    if not known and len(servers) > 1:
        candidates = servers[:connections]
        if len(candidates) * BYTES_PER_TEST <= TESTS_SHARE_OF_FILE * size:
            tested = candidates
    waiting: Deque[Range] = deque()
    position = 0
    while position < size:
        length = BYTES_PER_TEST if len(waiting) < len(tested) else BYTES_PER_RANGE
        waiting.append((position, min(position + length, size) - 1))
        position += length
    total = len(waiting)
    started: Dict[Range, float] = {}
    taken_twice: Set[Range] = set()
    fetched: Set[Range] = set()
    delivered: Dict[str, int] = {}
    judged: List[str] = []
    paces: List[float] = []
    lock = Lock()
    finished = Event()
    # What the connections hand over: a range with its bytes, an error, or None when a connection ends
    handed_over: "queue.Queue[Union[Tuple[Range, bytes], BaseException, None]]" = queue.Queue()

    def next_range() -> Optional[Range]:
        with lock:
            if waiting:
                taken = waiting.popleft()
                started[taken] = time.monotonic()
                return taken
            slow = [under_way for under_way in started if under_way not in fetched and under_way not in taken_twice]
            if not slow:
                return None
            taken = min(slow, key=lambda under_way: started[under_way])
            taken_twice.add(taken)
            return taken

    def best() -> str:
        with lock:
            remaining = [server for server in servers if server not in left]
            if not remaining:
                hostnames = [host(server) for server in servers]
                raise ArchiveConnectionError(f"Failed to download {filename}: none of the servers delivered it: {hostnames}")
            return _best_server(remaining, known)

    def leave(server: str, reason: str) -> None:
        with lock:
            if server not in left:
                left.add(server)
                _servers_known[_server_of(server)] = ServerFacts(0.0, 0.0)
                logger.debug(f"{host(server)} is used no more for {filename}: {reason}")

    def learn(server: str, count: int, seconds: float, latency: float, is_test: bool, is_warm: bool) -> None:
        """Takes in what one range showed of `server`, and leaves the server when it has fallen behind."""
        with lock:
            if is_test:
                # A test has its server to itself, so the time after its answer began tells the bandwidth
                bandwidth = count / max(seconds - latency, 1e-6)
                limit = known[server].connections if server in known else 0
                known[server] = _servers_known[_server_of(server)] = ServerFacts(bandwidth, latency, limit)
                logger.debug(
                    f"{host(server)}: {megabytes(bandwidth)} for one connection, answers in {latency * 1000:.0f} ms"
                )
                return
            # Only a range from a connection that was open already says how the server does in use
            if not is_warm or server in left or server not in known:
                return
            if judged != [server]:
                judged[:] = [server]
                paces.clear()
            # The pace of a range is taken over the whole request. Timing a part of it misleads once
            # several connections are at work: while one's thread waits for its turn to run, its
            # bytes pile up, and then seem to have come all at once.
            paces.append(count / max(seconds, 1e-6))
            others = [other for other in servers if other != server and other not in left and other in known]
            if len(paces) < 2 * RANGES_PER_JUDGEMENT or not others:
                return

            def middle(values: List[float]) -> float:
                return sorted(values)[len(values) // 2]

            at_first, lately = middle(paces[:RANGES_PER_JUDGEMENT]), middle(paces[-RANGES_PER_JUDGEMENT:])
            next_best = _best_server(others, known)
            # What the next best server would deliver here, if the two compare in use as they did in their tests
            expected_of_next_best = at_first * min(1.0, known[next_best].bandwidth / known[server].bandwidth)
            if lately < SHARE_OF_NEXT_BEST_TO_STAY * expected_of_next_best:
                left.add(server)
                known[server] = _servers_known[_server_of(server)] = known[server]._replace(
                    bandwidth=known[server].bandwidth * lately / at_first
                )
                logger.info(
                    f"{host(server)} slowed down from {megabytes(at_first)} to {megabytes(lately)} for each connection; "
                    f"going on with {host(next_best)}"
                )

    def fetch(
        session: requests.Session, taken: Range, test_server: Optional[str], used: Set[str], is_one_more: bool
    ) -> Optional[bytes]:
        def is_needless() -> bool:
            return finished.is_set() or taken in fetched

        def attempts_on(server: str) -> int:
            with lock:
                remaining = [other for other in servers if other not in left]
            return RANGE_ATTEMPTS_ON_THE_LAST_SERVER if remaining == [server] else RANGE_ATTEMPTS_PER_SERVER

        server = test_server
        failures = 0
        while True:
            if is_needless():
                return None
            if server is None or server in left:
                server = best()
                failures = 0
            try:
                answer = _download_range(session, server, taken[0], taken[1], timeout, is_needless)
            except (requests.exceptions.RequestException, ArchiveConnectionError) as e:
                if is_needless():
                    return None
                if is_one_more and not used:
                    # The server took the connections before this one and refused this one: it has
                    # reached what it takes at once, which is no reason to leave it
                    with lock:
                        connected[0] -= 1
                        limit = max(1, connected[0])
                        facts = known.get(server, ServerFacts(0.0, 0.0))
                        known[server] = _servers_known[_server_of(server)] = facts._replace(connections=limit)
                        waiting.appendleft(taken)
                        started.pop(taken, None)
                    logger.debug(f"{host(server)} takes {limit} connections at once and no more: {e}")
                    return None
                failures += 1
                if getattr(e, "status_code", 0) not in FINAL_ANSWERS and failures < attempts_on(server):
                    logger.debug(f"{host(server)} failed a range of {filename}, attempt {failures}: {e}")
                    if finished.wait(_seconds_before_attempt(failures)):
                        return None
                    continue
                leave(server, str(e))
                server = None
                continue
            if answer is None:
                return None
            data, seconds, latency = answer
            learn(server, len(data), seconds, latency, is_test=server == test_server, is_warm=server in used)
            used.add(server)
            with lock:
                delivered[server] = delivered.get(server, 0) + len(data)
            return data

    def connection(number: int, is_one_more: bool) -> None:
        try:
            test_server = tested[number] if number < len(tested) else None
            used: Set[str] = set()
            with requests.Session() as session:
                while not finished.is_set():
                    taken = next_range()
                    if taken is None:
                        return
                    data = fetch(session, taken, test_server, used, is_one_more)
                    test_server = None
                    if data is not None:
                        with lock:
                            fetched.add(taken)
                        handed_over.put((taken, data))
                    elif is_one_more and not used:
                        return
        except BaseException as e:
            handed_over.put(e)
        finally:
            handed_over.put(None)

    def connections_worth(megabits: float) -> int:
        """How many connections a download that delivers `megabits` a second is worth."""
        worth = connections + int(max(0.0, megabits - MEGABITS_BEFORE_EXTRA_CONNECTIONS) // MEGABITS_PER_EXTRA_CONNECTION)
        with lock:
            remaining = [server for server in servers if server not in left]
            in_use = _best_server(remaining, known) if remaining else None
            # A server that has refused a connection more takes no more than it had then
            limit = known[in_use].connections if in_use in known else 0
        return max(connections, min(worth, most_connections, limit or most_connections))

    connected = [connections]
    logger.debug(f"Downloading {filename} over {connections} connections; servers: {[host(server) for server in servers]}")
    # Daemon threads, since the download does not wait for a connection that is still busy at its end
    for number in range(connections):
        Thread(target=connection, args=(number, False), daemon=True).start()
    written: Set[Range] = set()
    errors: List[BaseException] = []
    busy = connections
    began = added_at = time.monotonic()
    arrived = 0
    try:
        with open(out, "wb") as fd:
            while len(written) < total and busy > 0:
                item = handed_over.get()
                if item is None:
                    busy -= 1
                elif isinstance(item, BaseException):
                    errors.append(item)
                elif item[0] not in written:
                    fd.seek(item[0][0])
                    fd.write(item[1])
                    written.add(item[0])
                    now = time.monotonic()
                    arrived += len(item[1])
                    megabits = 8 * arrived / max(now - began, SECONDS_OF_SPEED_AT_LEAST) / 1e6
                    # One more connection when the download is worth it and enough is left for it to fetch
                    if (
                        connected[0] < most_connections
                        and now - added_at >= SECONDS_BETWEEN_EXTRA_CONNECTIONS
                        and len(waiting) > connected[0]
                        and connected[0] < connections_worth(megabits)
                    ):
                        with lock:
                            connected[0] += 1
                        busy += 1
                        added_at = now
                        Thread(target=connection, args=(connected[0] - 1, True), daemon=True).start()
    finally:
        finished.set()
    if len(written) != total:
        # A full disk or another error of this machine counts before a server's
        own_errors = [error for error in errors if not isinstance(error, ArchiveConnectionError)]
        if own_errors or errors:
            raise (own_errors or errors)[0]
        raise ArchiveConnectionError(f"Failed to download {filename}: {total - len(written)} ranges are missing")
    with lock:
        most = max(delivered, key=lambda server: delivered[server])
        share = 100 * delivered[most] // max(sum(delivered.values()), 1)
    logger.info(f"Downloaded {filename} over {connected[0]} connections, {share}% of it from {host(most)}")
    return list(delivered)


def retry_on_errors(action: Callable[[], Any], acceptable_errors: Tuple, num_retries: int, name: str) -> Any:
    logger = getLogger("aqt.helper")
    for i in range(num_retries):
        try:
            retry_msg = f": attempt #{1 + i}" if i > 0 else ""
            logger.info(f"{name}{retry_msg}...")
            ret = action()
            if i > 0:
                logger.info(f"Success on attempt #{1 + i}: {name}")
            return ret
        except acceptable_errors as e:
            if i < num_retries - 1:
                continue  # just try again
            raise e from e


def retry_on_bad_connection(function: Callable[[str], Any], base_url: str) -> Any:
    logger = getLogger("aqt.helper")
    fallback_url = secrets.choice(Settings.fallbacks)
    try:
        return function(base_url)
    except ArchiveConnectionError:
        logger.warning(f"Connection to '{base_url}' failed. Retrying with fallback '{fallback_url}'.")
        return function(fallback_url)


# get_hash starts no new attempt after this many seconds; each attempt also retries a failed
# connection itself, max_retries_on_connection_error times
SECONDS_TO_RETRIEVE_A_HASH_AT_MOST = 60.0


def get_hash(archive_path: str, algorithm: str, timeout: Tuple[float, float]) -> bytes:
    """
    Downloads a checksum and unhexlifies it to a `bytes` object, guaranteed to be the right length.
    Raises ChecksumDownloadFailure if the download failed, or if the checksum was un unexpected length.

    :param archive_path: The path to the file that we want to check, not the path to the checksum.
    :param algorithm:    sha256 is the only safe value to use here.
    :param timeout:      The timeout used by getUrl.
    :return:             A checksum in `bytes`
    """
    logger = getLogger("aqt.helper")
    hash_lengths = {"sha256": 64, "sha1": 40, "md5": 32}
    mirrors = list(Settings.trusted_mirrors)
    deadline = time.monotonic() + SECONDS_TO_RETRIEVE_A_HASH_AT_MOST
    attempts = 0
    while mirrors and attempts < Settings.max_retries_to_retrieve_hash and time.monotonic() < deadline:
        base_url = mirrors[attempts % len(mirrors)]
        attempts += 1
        url = posixpath.join(base_url, f"{archive_path}.{algorithm}")
        logger.debug(f"Attempt to download checksum at {url}")
        try:
            r = getUrl(url, timeout)
            # sha256 & md5 files are: "some_hash archive_filename"
            _hash = r.split(" ")[0]
            if len(_hash) == hash_lengths[algorithm]:
                return binascii.unhexlify(_hash)
        except FileNotOnServer:
            mirrors.remove(base_url)
        except (ArchiveConnectionError, ArchiveDownloadError, binascii.Incomplete, binascii.Error):
            pass
    filename = archive_path.split("/")[-1]
    raise ChecksumDownloadFailure(
        f"Failed to download checksum for the file '{filename}' from mirrors '{Settings.trusted_mirrors}"
    )


def file_has_hash(path: Path, algorithm: str, expected: bytes) -> bool:
    """
    Tells whether the file at `path` exists and its checksum, by `algorithm`, is `expected`, the
    raw bytes that `get_hash` returns. The file is read in pieces, so a large archive does not
    have to fit in memory.
    """
    if not path.is_file():
        return False
    hash = hashlib.new(algorithm, usedforsecurity=False)
    with open(path, "rb") as f:
        for piece in iter(lambda: f.read(1024 * 1024), b""):
            hash.update(piece)
    return hash.digest() == expected


def altlink(url: str, alt: str) -> str:
    """
    Blacklisting redirected(alt) location based on Settings. Blacklist configuration.
    When found black url, then try download an url + .meta4 that is a metalink version4
    xml file, parse it and retrieve the best alternative url.
    """
    logger = getLogger("aqt.helper")
    if not any(alt.startswith(b) for b in Settings.blacklist):
        return alt
    try:
        m = _get_meta(url)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
        logger.error("Got connection error. Fall back to recovery plan...")
        return alt
    else:
        # Expected response->'application/metalink4+xml; charset=utf-8'
        if not _check_content_type(m.headers["content-type"]):
            logger.error("Unexpected meta4 response;content-type: {}".format(m.headers["content-type"]))
            return alt
        try:
            mirror_xml = ElementTree.fromstring(m.text)
            meta_urls: Dict[str, str] = {}
            for f in mirror_xml.iter("{urn:ietf:params:xml:ns:metalink}file"):
                for u in f.iter("{urn:ietf:params:xml:ns:metalink}url"):
                    meta_urls[u.attrib["priority"]] = u.text
            mirrors = [meta_urls[i] for i in sorted(meta_urls.keys(), key=lambda x: int(x))]
        except Exception:
            exc_info = sys.exc_info()
            logger.error("Unexpected meta4 file; parse error: {}".format(exc_info[1]))
            return alt
        else:
            # Return first priority item which is not blacklist in mirrors list,
            # if not found then return alt in default
            try:
                return next(mirror for mirror in mirrors if not any(mirror.startswith(b) for b in Settings.blacklist))
            except StopIteration:
                return alt


class MyQueueListener(QueueListener):
    def __init__(self, queue) -> None:
        handlers: List[Handler] = []
        super().__init__(queue, *handlers)

    def handle(self, record) -> None:
        """
        Handle a record from subprocess.
        Override logger name then handle at proper logger.
        """
        record = self.prepare(record)
        logger = getLogger("aqt.installer")
        record.name = "aqt.installer"
        logger.handle(record)


def ssplit(data: str) -> Generator[str, None, None]:
    for element in data.split(","):
        yield element.strip()


def effective_package_name(name: str) -> str:
    """Normalize iOS architecture spellings for matching, never for download URLs."""
    return re.sub(
        r"(^|\.)(?:qtfor)?ios\.(device|simulator_arm64|simulator_x86_64)(?=$|\.)",
        r"\1ios_\2",
        name,
    )


def xml_to_modules(
    xml_text: str,
    predicate: Callable[[Element], bool],
) -> Dict[str, Dict[str, str]]:
    """Converts an XML document to a dict of `PackageUpdate` dicts, indexed by effective package name.
    The original `Name` field is retained for repository URLs.
    Only report elements that satisfy `predicate(element)`.
    Reports all keys available in the PackageUpdate tag as strings.

    :param xml_text: The entire contents of an xml file
    :param predicate: A function that decides which elements to keep or discard
    """
    try:
        parsed_xml = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as perror:
        raise ArchiveListError(f"Downloaded metadata is corrupted. {perror}") from perror
    packages: Dict[str, Dict[str, str]] = {}
    for packageupdate in parsed_xml.iter("PackageUpdate"):
        if not predicate(packageupdate):
            continue
        name = effective_package_name(packageupdate.find("Name").text)
        packages[name] = {}
        for child in packageupdate:
            if child.tag == "UpdateFile":
                for attr in "CompressedSize", "UncompressedSize":
                    if attr not in child.attrib:
                        continue
                    packages[name][attr] = humanize.naturalsize(child.attrib[attr], gnu=True)
            else:
                packages[name][child.tag] = child.text
    return packages


class MyConfigParser(ConfigParser):
    def __init__(self) -> None:
        super().__init__()
        self.acceptable_env_keys = [
            "MIRRORS_TRUSTED_MIRRORS",
            "MIRRORS_BLACKLIST",
            "MIRRORS_FALLBACKS",
        ]

    def getlist(self, section: str, option: str, fallback: List[str] = []) -> List[str]:
        value = self.getenv(section, option)
        if value is None:
            value = self.get(section, option, fallback=None)

        if value is None:
            return fallback
        try:
            result = list(filter(None, (x.strip() for x in value.splitlines())))
        except Exception:
            result = fallback
        return result

    def getlistint(self, section: str, option: str, fallback: List[int] = []) -> List[int]:
        try:
            result = [int(x) for x in self.getlist(section, option)]
        except Exception:
            result = fallback
        return result

    def getenv(self, section, option):
        key = section.upper() + "_" + option.upper()
        if key in self.acceptable_env_keys:
            value = os.environ.get("AQT_" + key)
            if value is None:
                return None
            return value.replace(",", "\n")


class SettingsClass:
    """
    Class to hold configuration and settings.
    Actual values are stored in 'settings.ini' file.
    """

    # this class is Borg
    _shared_state: Dict[str, Any] = {
        "config": None,
        "configfile": None,
        "loggingconf": None,
        "_allow_missing_hash": False,
        "_temp_dir": None,
        "_lock": Lock(),
    }

    def __init__(self) -> None:
        self.config: Optional[ConfigParser]
        self._lock: Lock
        self._allow_missing_hash: bool
        self._temp_dir: Optional[str]
        self._initialize()

    def __new__(cls, *p, **k):
        self = object.__new__(cls, *p, **k)
        self.__dict__ = cls._shared_state
        return self

    def _initialize(self) -> None:
        """Initialize configuration if not already initialized."""
        if self.config is None:
            with self._lock:
                if self.config is None:
                    self.config = MyConfigParser()
                    self.configfile = os.path.join(os.path.dirname(__file__), "settings.ini")
                    self.loggingconf = os.path.join(os.path.dirname(__file__), "logging.ini")
                    self.config.read(self.configfile)

    def _get_config(self) -> ConfigParser:
        """Safe getter for config that ensures it's initialized."""
        self._initialize()
        assert self.config is not None
        return self.config

    def set_allow_missing_hash_for_session(self, value: bool) -> None:
        """
        Sets whether an Updates.xml whose checksum cannot be downloaded is used without a check, for
        the current session. Only the --UNSAFE-allow-missing-hash flag turns it on; settings.ini has
        no such option, so it is never on by default.
        """
        self._allow_missing_hash = value

    def load_settings(self, file: Optional[Union[str, TextIO]] = None) -> None:
        if self.config is None:
            return

        if file is not None:
            if isinstance(file, str):
                result = self.config.read(file)
                if len(result) == 0:
                    raise IOError("Fails to load specified config file {}".format(file))
                self.configfile = file
            else:
                # passed through command line argparse.FileType("r")
                self.config.read_file(file)
                self.configfile = file.name
                file.close()
        else:
            with open(self.configfile, "r") as f:
                self.config.read_file(f)

    @property
    def qt_installer_cache_path(self) -> str:
        """Path for Qt installer cache."""
        config = self._get_config()
        # If no cache_path or blank, return default without modifying config
        if not config.has_option("qtofficial", "cache_path") or config.get("qtofficial", "cache_path").strip() == "":
            return str(get_default_local_cache_path())
        return config.get("qtofficial", "cache_path")

    @property
    def qt_installer_temp_path(self) -> str:
        """
        Path of the folder the official Qt installer is downloaded into and started from.

        It is a folder of this run's own, which only this user can read, made when first asked for
        and removed when the program ends. It lies in the `temp_dir` of the settings, or in the
        system's temporary folder when that is blank, so nothing else in either is ever touched.
        """
        if self._temp_dir is None:
            configured = self._get_config().get("qtofficial", "temp_dir", fallback="").strip()
            if configured:
                Path(configured).mkdir(parents=True, exist_ok=True)
            self._temp_dir = tempfile.mkdtemp(prefix="aqt-", dir=configured or None)
            atexit.register(shutil.rmtree, self._temp_dir, ignore_errors=True)
        return self._temp_dir

    @property
    def archive_download_location(self):
        return self.config.get("aqt", "archive_download_location", fallback=".")

    @property
    def always_keep_archives(self):
        return self.config.getboolean("aqt", "always_keep_archives", fallback=False)

    @property
    def concurrency(self):
        """concurrency configuration.

        :return: concurrency
        :rtype: int
        """
        return self.config.getint("aqt", "concurrency", fallback=4)

    @property
    def blacklist(self):
        """list of sites in a blacklist

        :returns: list of site URLs(scheme and host part)
        :rtype: List[str]
        """
        return self.config.getlist("mirrors", "blacklist", fallback=[])

    @property
    def baseurl(self):
        return self.config.get("aqt", "baseurl", fallback="https://download.qt.io")

    @property
    def connection_timeout(self):
        return self.config.getfloat("requests", "connection_timeout", fallback=3.5)

    @property
    def response_timeout(self):
        return self.config.getfloat("requests", "response_timeout", fallback=10)

    @property
    def max_retries(self):
        """Deprecated: please use `max_retries_on_connection_error` and `max_retries_on_checksum_error` instead!"""
        return self.config.getfloat("requests", "max_retries", fallback=5)

    @property
    def max_retries_on_connection_error(self):
        return self.config.getfloat("requests", "max_retries_on_connection_error", fallback=self.max_retries)

    @property
    def max_retries_on_checksum_error(self):
        return self.config.getint("requests", "max_retries_on_checksum_error", fallback=int(self.max_retries))

    @property
    def connections(self):
        return self.config.getint("requests", "connections", fallback=8)

    @property
    def max_connections(self):
        return max(self.connections, self.config.getint("requests", "max_connections", fallback=32))

    @property
    def max_mirrors_tested(self):
        return self.config.getint("requests", "max_mirrors_tested", fallback=8)

    @property
    def max_retries_to_retrieve_hash(self):
        return self.config.getint("requests", "max_retries_to_retrieve_hash", fallback=int(self.max_retries))

    @property
    def hash_algorithm(self):
        return self.config.get("requests", "hash_algorithm", fallback="sha256")

    @property
    def ignore_hash(self):
        return self.config.getboolean("requests", "INSECURE_NOT_FOR_PRODUCTION_ignore_hash", fallback=False)

    @property
    def allow_missing_hash(self) -> bool:
        return self._allow_missing_hash

    @property
    def backoff_factor(self):
        return self.config.getfloat("requests", "retry_backoff", fallback=0.1)

    @property
    def trusted_mirrors(self):
        return self.config.getlist("mirrors", "trusted_mirrors", fallback=[self.baseurl])

    @property
    def fallbacks(self):
        return self.config.getlist("mirrors", "fallbacks", fallback=[])

    @property
    def kde_patches(self):
        return self.config.getlist("kde_patches", "patches", fallback=[])

    @property
    def print_stacktrace_on_error(self):
        return self.config.getboolean("aqt", "print_stacktrace_on_error", fallback=False)

    @property
    def min_module_size(self):
        """
        Some modules in the Qt repository contain only empty directories.
        We have found that these modules are no more than 40 bytes after decompression.
        This setting is used to filter out these empty modules in `list-*` output.
        """
        return self.config.getint("aqt", "min_module_size", fallback=41)

    # Qt Commercial Installer properties
    @property
    def qt_installer_timeout(self) -> int:
        """Timeout for Qt commercial installer operations in seconds."""
        return self._get_config().getint("qtofficial", "installer_timeout", fallback=3600)

    @property
    def qt_installer_operationdoesnotexisterror(self) -> str:
        """Handle OperationDoesNotExistError in Qt installer."""
        return self._get_config().get("qtofficial", "operation_does_not_exist_error", fallback="Ignore")

    @property
    def qt_installer_overwritetargetdirectory(self) -> str:
        """Handle overwriting target directory in Qt installer."""
        return self._get_config().get("qtofficial", "overwrite_target_directory", fallback="No")

    @property
    def qt_installer_stopprocessesforupdates(self) -> str:
        """Handle stopping processes for updates in Qt installer."""
        return self._get_config().get("qtofficial", "stop_processes_for_updates", fallback="Cancel")

    @property
    def qt_installer_installationerrorwithcancel(self) -> str:
        """Handle installation errors with cancel option in Qt installer."""
        return self._get_config().get("qtofficial", "installation_error_with_cancel", fallback="Cancel")

    @property
    def qt_installer_installationerrorwithignore(self) -> str:
        """Handle installation errors with ignore option in Qt installer."""
        return self._get_config().get("qtofficial", "installation_error_with_ignore", fallback="Ignore")

    @property
    def qt_installer_associatecommonfiletypes(self) -> str:
        """Handle file type associations in Qt installer."""
        return self._get_config().get("qtofficial", "associate_common_filetypes", fallback="Yes")

    @property
    def qt_installer_telemetry(self) -> str:
        """Handle telemetry settings in Qt installer."""
        return self._get_config().get("qtofficial", "telemetry", fallback="No")

    @property
    def qt_installer_unattended(self) -> bool:
        """Control whether to use unattended installation flags."""
        return self._get_config().getboolean("qtofficial", "unattended", fallback=True)

    def qt_installer_cleanup(self) -> None:
        """Empties the official installer's folder, if this run has made one."""
        if self._temp_dir is None or not Path(self._temp_dir).is_dir():
            return
        for item in Path(self._temp_dir).iterdir():
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()


Settings = SettingsClass()


def _logging_config(log_file: str) -> Optional[ConfigParser]:
    """
    Returns the logging configuration with `log_file` applied to its handler named `file`.

    An empty `log_file` removes the handler, so that no log file is written. Any other value
    takes the place of the log file's path and leaves the handler's other arguments as they are.
    Returns None when the configuration has no such handler, or cannot be read.
    """
    config = ConfigParser()
    try:
        config.read(Settings.loggingconf)
    except ConfigParserError:
        return None
    if not config.has_section("handler_file"):
        return None
    if log_file:
        # The handler's arguments are a Python tuple that starts with the path.
        try:
            arguments = tuple(ast.literal_eval(config.get("handler_file", "args", fallback="()")))
        except (ValueError, SyntaxError, TypeError, ConfigParserError):
            arguments = ()
        # ConfigParser reads '%' as the start of an interpolation, so each one is doubled.
        config.set("handler_file", "args", repr((log_file, *arguments[1:])).replace("%", "%%"))
        return config
    config.remove_section("handler_file")
    # The handler is named in the list of all handlers and in each logger that uses it.
    handler_lists = [("handlers", "keys")]
    handler_lists += [(section, "handlers") for section in config.sections() if section.startswith("logger_")]
    for section, option in handler_lists:
        if config.has_option(section, option):
            handlers = [name.strip() for name in config.get(section, option).split(",")]
            config.set(section, option, ",".join(name for name in handlers if name != "file"))
    return config


def setup_logging(env_key="LOG_CFG", log_file_env_key="AQT_LOG_FILE"):
    config = os.getenv(env_key, None)
    own_config = config is not None and os.path.exists(config)
    if own_config:
        Settings.loggingconf = config
    log_file = os.getenv(log_file_env_key, None)
    if log_file is None and not own_config:
        # aqt's own configuration writes a log file only when one is asked for
        log_file = ""
    changed_config = None if log_file is None else _logging_config(log_file)
    if changed_config is None:
        logging.config.fileConfig(Settings.loggingconf)
        # Said once, by the program itself and not by each of its download workers
        if log_file and multiprocessing.parent_process() is None:
            getLogger("aqt.helper").warning(
                f"{log_file_env_key} is ignored: the logging configuration {Settings.loggingconf} "
                "has no handler named 'file'."
            )
        return
    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
    logging.config.fileConfig(changed_config)


def safely_run(cmd: List[str], timeout: int) -> Any:
    try:
        result = subprocess.run(cmd, shell=False, timeout=timeout)
        return result
    except Exception:
        raise


def safely_run_save_output(cmd: List[str], timeout: int) -> Any:
    try:
        result = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=timeout)
        return result
    except Exception:
        raise


def extract_auth(args: List[str]) -> Tuple[Union[str, None], Union[str, None], Union[List[str], None]]:
    username = None
    password = None
    i = 0
    while i < len(args):
        if args[i] == "--email":
            if i + 1 < len(args):
                username = args[i + 1]
                del args[i : i + 2]
            else:
                del args[i]
            continue
        elif args[i] == "--pw":
            if i + 1 < len(args):
                password = args[i + 1]
                del args[i : i + 2]
            else:
                del args[i]
            continue
        i += 1
    return username, password, args


def download_installer(base_url: str, installer_filename: str, target_path: Path, timeout: Tuple[float, float]) -> None:
    base_path = f"official_releases/online_installers/{installer_filename}"
    url = f"{base_url}/{base_path}"
    try:
        hash = get_hash(base_path, Settings.hash_algorithm, timeout)
        downloadBinaryFile(url, target_path, Settings.hash_algorithm, hash, timeout=timeout)
    except Exception as e:
        raise RuntimeError(f"Failed to download installer: {e}")


def prepare_installer(installer_path: Path, os_name: str) -> Path:
    """
    Prepares the installer for execution. This may involve setting the correct permissions or
    extracting the installer if it's packaged. Returns the path to the installer executable.
    """
    if os_name == "linux":
        os.chmod(installer_path, 0o500)
        return installer_path
    elif os_name == "mac":
        volume_path = Path(f"/Volumes/{str(uuid.uuid4())}")
        subprocess.run(
            ["hdiutil", "attach", str(installer_path), "-mountpoint", str(volume_path)],
            stdout=subprocess.DEVNULL,
            check=True,
        )
        try:
            src_app_name = next(volume_path.glob("*.app")).name
            dst_app_path = installer_path.with_suffix(".app")
            shutil.copytree(volume_path / src_app_name, dst_app_path)
        finally:
            subprocess.run(["hdiutil", "detach", str(volume_path), "-force"], stdout=subprocess.DEVNULL, check=True)
        return dst_app_path / "Contents" / "MacOS" / Path(src_app_name).stem
    else:
        return installer_path


def redact_credentials(cmd: List[str]) -> List[str]:
    """Return a copy of cmd with values following --email/--pw replaced by '***'."""
    redacted = cmd.copy()
    for i in range(len(redacted) - 1):
        if redacted[i] in ("--email", "--pw"):
            redacted[i + 1] = "***"
    return redacted
