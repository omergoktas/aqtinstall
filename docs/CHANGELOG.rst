:tocdepth: 1

.. default-role:: any

.. _changes:

==========
ChangeLog
==========

All notable changes to this project will be documented in this file.

`Unreleased`_
=============

`v5.0.1`_ (1, Jan. 2027)
========================

Fixed
-----
- ``install-qt --archives`` takes an extension with its version in ``--modules`` again, such as
  ``qtpdf@6.140.0``, which 5.0.0 called an unknown archive
- ``install-qt --archives`` no longer leaves out the debug information of an add-on that ``--modules``
  names, such as ``qtcharts.debug_information``, where the add-on itself is not named too

`v5.0.0`_ (1, Jan. 2027)
========================

Added
-----
- ``uninstall-doc`` command, which removes the documentation of a Qt version that aqt installed, or
  only that of some modules, Qt's own such as ``qtcore`` and add-ons alike
- ``uninstall-qt --modules`` also takes the parts of Qt itself, such as ``qtsvg``; with the last of
  them the whole Qt goes
- ``list-qt`` takes the folder of a build in place of the host and the architecture, as
  ``install-qt`` does: ``aqt list-qt gcc_arm64 desktop --modules 6.12.1``

Changed
-------
- Only a 404 or 410 from Qt's own server means that a Qt version, a tool or an extension does not
  exist, or from any server where ``INSECURE_NOT_FOR_PRODUCTION_ignore_hash`` is on. Any other
  failure is named with the server's address and its answer, and ends the command, also
  ``--modules all`` and the listings, which left extensions out without a word before
- An unknown name in ``--archives`` ends every ``install-*`` command before anything is downloaded,
  with the names there are, where ``install-qt`` only warned before
- When a server fails, the next one is asked at once, and the last one again as often as
  ``max_retries_on_connection_error`` says. The ``fallbacks`` are asked in the order of the list
  instead of one of them at random. A server that answers with an error is passed over for that file,
  one that cannot be reached for the rest of the run, and both are printed
- The fastest mirror of the test serves the download, however long it takes to answer
- A server may stay silent as long as ``response_timeout`` or ``--timeout`` says, no longer 4 seconds
  at most, and ``--timeout`` counts for the downloads too
- A checksum is asked for ``max_retries_to_retrieve_hash`` times in all, with no other limit
- One run of aqt at a time works in an output directory and in an ``--archive-dest`` folder. A second
  one waits for the first and says so. The lock is on the files ``.aqtinstall/lock`` and
  ``.aqt.lock``, which stay there
- The record of an archive says that it is unfinished from before its first file is unpacked until
  its last one is, and the same for a removal. What a stopped run left unfinished is cleared away by
  the next run in that directory, and after Ctrl+C or an error by the same run
- ``install-qt`` and ``list-installed`` look for every file an archive brought instead of three of
  them, and an archive that misses one is installed again
- An unfinished download is called ``<archive>.<number>.aqt.part``, and only such files are deleted
  from an ``--archive-dest`` folder
- Without ``--archive-dest``, the archives go to a temporary folder in ``.aqtinstall`` instead of the
  system's, so the next run also clears away what a killed one had downloaded
- Patching writes each file in one step, so a stopped run leaves no file half written, and leaves a
  file alone that needs no change
- An install that finds everything in place ends well in a folder that cannot be written to
- ``--modules`` and ``--long-modules`` of ``list-qt`` stand behind the host and the target, as
  ``--archives`` already had to

Removed
-------
- The ``max_connections`` setting: a download has as many connections as ``connections`` says
- Two fallback mirrors that are gone, ``qt-mirror.dannhauer.de`` and ``mirrors.ukfast.co.uk``

Fixed
-----
- An install that was killed while it unpacked could leave links that every later run stopped at, with
  a ``FileExistsError``
- An install no longer waits forever when the system ends one of its processes, such as when memory
  runs out; it stops and says so
- The worker processes end with the main one, however that ends
- Ctrl+C ends every command with a plain message instead of a traceback
- ``connections: 0`` no longer makes an install wait forever; it counts as ``1``
- A server that redirects to a path without its own name is followed there, and one that redirects
  forever or to nowhere, or sends what cannot be unpacked, is named instead of ending in a traceback

`v4.6.0`_ (16, Dec. 2026)
=========================

Added
-----
- ``install-qt``, ``install-src``, ``install-doc``, ``install-example`` and ``list-*`` see the
  modules Qt 6.12.1 and newer keep in separate repositories beside the main one, such as
  ``qt6_6121_qtlocation`` and ``qt6_6121_qt3d``, on every host and target; they are read only
  when a requested module is missing from the main repository, for ``-m all`` and for listings
- ``install-qt --archives`` warns about names the build has no archive for, and installs the rest

Changed
-------
- A download goes to a file of its own beside its final name and replaces that name only once its
  checksum matches, so installs sharing one ``--archive-dest`` folder cannot spoil each other's
  archives and a cut-off download leaves nothing behind
- A failing or stalled part of a multi-connection download is asked again from the same server,
  with a growing wait, before the server is left, and the last server is never left on one error
- A file whose checksum does not match marks the servers it came from as failed, so the next
  attempt takes another mirror
- A missing checksum file or folder listing (404 or 410) is final: no retries and no fallback
  mirror
- Lookups of ``Updates.xml`` and checksums reuse one connection per thread
- ``uninstall-qt`` deletes the records before the files, so a removal cut off halfway, such as by a
  file in use on Windows, never leaves records of missing files
- A dry run leaves out the archives already installed, and a run with nothing to install starts no
  worker processes
- Patching keeps each file's own line endings, where Windows turned LF files into CRLF
- Errors about file permissions name the file, and say when Windows holds it open for another
  program; a crash asks for a report at this fork's issue tracker

Removed
-------
- ``--UNSAFE-ignore-hash``, which only skipped the check of ``Updates.xml``, since the download
  workers reread ``settings.ini``; the fork refuses an unchecked ``Updates.xml`` since 4.4.0
- The ``7zcmd`` setting, whose only use was in place of a missing ``py7zr``, now a dependency
- Unused ``Updates.xml`` parsing and dead fallbacks for Python older than 3.12

Fixed
-----
- ``Updates.xml`` is checked against the bytes received, not text re-encoded as UTF-8
- A full disk is reported as such, not as a download error
- Installs that share one ``--archive-dest`` folder without ``--keep`` no longer fail when one of
  them cannot delete an archive the other still unpacks, as on Windows, or finds it deleted already

`v4.5.2`_ (13, Dec. 2026)
=========================

Fixed
-----
- ``list-qt``'s version listing, ``--latest-version``, ``--spec`` and ``latest``, and
  ``install-qt``'s version spec, take Android 6.7 and newer from ``all_os`` whichever desktop host
  is named, where they stopped at 6.7.3, so ``latest`` meant 6.7.3, or 6.6.3 with an
  architecture, and a spec such as ``>=6.8`` found nothing

`v4.5.1`_ (13, Dec. 2026)
=========================

Changed
-------
- The README is Markdown and describes the standalone programs and how the fork differs from
  upstream

Fixed
-----
- ``list-qt --arch``, ``--modules``, ``--long-modules`` and ``--archives`` read Android 6.7 and
  newer from ``all_os`` whichever desktop host is named, as 4.5.0 said they did, where they asked
  the host's own ``android`` folder, which holds 6.7 only nested in a layout aqt does not read and
  nothing after it
- ``list-qt windows android --arch`` lists Android's architectures for Qt 6.11 and newer instead
  of Windows' desktop ones

`v4.5.0`_ (13, Dec. 2026)
=========================

Added
-----
- ``aqt install-qtcreator`` and ``aqt list-qtcreator`` install and list prebuilt Qt Creator
  releases from ``official_releases/qtcreator`` and ``archive/qtcreator`` (preferring
  ``qtcreator-signed.7z`` on macOS and including ``qtcreatorcdbext.7z`` and ``wininterrupt.7z``
  on Windows)

Changed
-------
- Post-install patching in ``Updater.update()`` and ``--noarchives`` add-on installs now follows
  Qt's Maintenance Tool across desktop and cross-compiled builds (``bin/qt.conf``,
  ``libexec/qt.conf``, ``target_qt.conf``, ``lib/cmake/*.cmake``, ``mkspecs/*.pri``, ``qt-cmake``
  wrappers, ``.prl``/``.pc``/``.la`` files, and Unix execute bits on scripts from Windows-built
  archives)
- A build's ``qt.conf`` and ``target_qt.conf`` name ``Docs/Qt-<version>`` and
  ``Examples/Qt-<version>`` only when those folders exist, keeping the build's own ``doc`` and
  ``examples`` folders otherwise, and ``install-doc`` / ``install-example`` update existing builds
  of that version after extracting
- ``install-doc --archives`` stops with an error when an archive name is not among the base
  documentation archives
- ``list-qt --arch`` prints Android and Windows 6.11+ architectures in deterministic sorted order

Fixed
-----
- ``target_qt.conf`` now writes ``HostSpec=win32-arm64-msvc`` for Windows ARM64 MSVC hosts
  (reading ``QT6_HOST_INFO_QMAKE_MKSPEC`` from the host kit's ``Qt6HostInfoConfig.cmake`` when
  installed)
- ``install-qt`` and ``list-qt`` now resolve Android extension folders under ``all_os/extensions``
  whichever host is named
- ``install-doc -m all`` and ``install-example -m all`` record each module's package under its
  own module name instead of ``doc`` or ``examples``
- ``list-installed`` and ``install-qt`` treat an archive record whose ``.files`` list is missing
  as not installed, and a build installed with ``--archives`` records the number of archives taken
  so ``list-installed`` lists it
- ``uninstall-qt`` refuses to remove a module from a symlinked Qt folder and never follows a
  symlink inside a Qt build out of the build's folder
- Version listing skips unexpected non-version folders on the server instead of failing

`v4.4.3`_ (29, Nov. 2026)
=========================

Changed
-------
- The Linux programs are built in Rocky Linux 9.0, the first RHEL 9, with the packages of that
  release, and with Astral's standalone Python 3.12, so they run on every RHEL 9; a newer Rocky 9
  puts its own libgcc_s into the program, which needs a function that RHEL's glibc has only from
  9.7 on, _dl_find_object

`v4.4.2`_ (29, Nov. 2026)
=========================

Changed
-------
- The Linux programs are built in Rocky Linux 9 with its own Python 3.12, so they run on glibc
  2.34, RHEL 9's, and every newer one; built with Ubuntu 22.04's Python, they needed glibc 2.35

`v4.4.1`_ (23, Nov. 2026)
=========================

Added
-----
- Each release carries ``aqt`` as a standalone program for Linux, macOS and Windows, each on AMD64
  and ARM64, built with PyInstaller, which needs no Python and no git to install

Changed
-------
- The release workflow builds those programs on six runners, checks that each starts and names
  the release's version, and installs PyInstaller and what it brings pinned by their hashes. It no
  longer builds programs for x86 Windows, no longer fills a "Continuous" release, and attaches
  the programs with ``gh`` in place of a third-party action

`v4.4.0`_ (17, Nov. 2026)
=========================

Added
-----
- ``--UNSAFE-allow-missing-hash`` lets an install use an ``Updates.xml`` whose checksum cannot
  be downloaded, without checking it

Changed
-------
- An ``Updates.xml`` whose checksum cannot be downloaded stops the install with an error, where
  aqt used to warn and use the file unchecked. A file that does not exist, such as the
  ``Updates.xml`` of a Qt version that was never released, is still reported as such
- Every package aqt takes is pinned to one version, the dependencies of its dependencies and
  the packages that build it too, so an install of a tag gets the same packages every time
- Python 3.12 or newer is required, since one of the pinned packages, soupsieve 4.1.1, needs
  Python 3.11.5, and Python 3.10 has reached its end of life
- The workflows name every action by its commit

`v4.3.0`_ (16, Nov. 2026)
=========================

Added
-----
- With ``--keep``, an archive that is already in the archive folder and whose checksum
  matches the one Qt's server gives is installed from there instead of being downloaded
  again, so ``--keep --archive-dest <folder>`` makes the folder a cache of downloads

Changed
-------
- ``--keep`` no longer downloads and unpacks an archive that is installed already

`v4.2.0`_ (15, Nov. 2026)
=========================

Added
-----
- ``install-qt --host-folder <folder>`` names the desktop Qt whose tools an Android, iOS or
  WebAssembly build runs, such as ``msvc2022_arm64``. Without it, aqt looks for an installed
  desktop Qt, and on Windows it takes a MinGW build, installed or not

`v4.1.1`_ (15, Nov. 2026)
=========================

Fixed
-----
- A module added on top of an Android or iOS Qt build no longer doubles the desktop folder's
  name in the ``HostPrefix`` line of ``bin/target_qt.conf``

`v4.1.0`_ (15, Nov. 2026)
=========================

Added
-----
- ``install-qt`` and ``uninstall-qt`` accept the folder of a Qt build, such as ``gcc_arm64``,
  in place of the host and the architecture, so a folder that ``list-installed`` prints can be
  removed by its name

`v4.0.0`_ (15, Nov. 2026)
=========================

The first version of the fork at github.com/omergoktas/aqtinstall, which counts its versions
on its own from here on. It holds everything that came after v3.3.0, the fork's own changes
and those that miurahr/aqtinstall had not released.

Fixed
-----
- Linux ARM64's pkg-config files name the folder Qt is installed into
- The default architecture of a Windows ARM64 desktop Qt
- A 7z archive is told from a zip file by its signature
- A server's error answer, or a connection that breaks, sends the download to another mirror
- The tests no longer touch the home folder of whoever runs them
- fix list-qt-official, install-qt-official on macOS(#1015)
- fix list-qt-official wrt types (#990)
- fix IFW repository URLs (#1008)
- redact official-installer credentials in logs (#1026, #1019)
- fix test_connection (#987)
- NLUUG mirror URLs (#1006, #1005)
- Patching for Qt 6.10.1 cross compile (#952)
- fix qt-official-mac-arm64 installation (#948)
- fix spec version input for all_os, wasm for Qt 6.8.0+ (#927, #926)

Added
-----
- Download large archives over several connections to the fastest mirror
- The iOS kits of Qt 6.12
- Pass over archives that an earlier run installed, so a run that was cut off goes on where it stopped
- ``uninstall-qt`` command, which removes a Qt that aqt installed, or only some of its add-on modules
- ``list-installed`` command, which lists the Qt builds in an output directory with their add-on modules
- ``AQT_LOG_FILE`` environment variable to name a log file
- Release binaries for windows-arm64, macos15-arm64 (#931)
- log commands of safely_run and safely_run_save_output (#1026)
- Support Qt 6.11+ for Windows X64(#1000)
- Support environment variable for config (#993)

Changed
-------
- No ``aqtinstall.log`` is written unless ``AQT_LOG_FILE`` names a log file
- Minimum Python 3.10 (#970)
- Migrate TOX configuration to native toml (#962)
- Correct a config example and typos in a manual (#1034, #1033)
- Use Ruff as a linter (#1030)
- Improve test code (#1017, #1015)
- Bump py7zr@1.1.3 for security (#1028)
- Update README badge (#1031)
- Update CI to run python 3.14, update dependencies, and more (#1013, #1012, #1009, #969, #1010, #972, #973, #968, #961)
- Update CI/CD Actions to pin hash for safety (#934)
- Update a continuous delivery code (#1011)
- Update document build CI config (#991, #1001)
- Update wasm install test code (#985)
- Clean dead code (#989)
- Update test and check code (#988, #966)
- Skip patching license for Qt 6.7+ (#984)
- Improve external extractor execution (#979)
- pyproject.toml license configuration (#971)

Removed
-------
- Publishing to PyPI: the fork is installed from its repository, by its version's tag
- CODE_OF_CONDUCT and its reference (#994, #1014)

`v3.3.0`_ (2, June, 2025)
=========================

Fixed
-----
- Fix arch guessing error when version not fully qualified, fix list-qt android, add --UNSAFE-ignore-hash, add --use-official-installer to list-qt (#909)
- Add --use-official-installer, fix official installer download after update 4.9 (#906)

Added
-----
- update host windows_arm64 files as we do with windows (#914)

Changed
-------
- Documentation: Add --use-official-installer, --dry-run, --UNSAFE-ignore-hash, examples (#907)


`v3.2.1`_ (16, March, 2025)
===========================

Fixed
-----
- variable become undefined when extension not exist or connection error (#868)
- Fix missing log statement for taget_qt.conf (#901)
- Fix error running official installer on macOS (#898)
- Fix CI when testing ARM64 cross compilation job (#897)
- Commercial fixes, CI tests (#883)

Added
-----
- Commercial command document (#886)

Changed
-------
- Use latest jom for test (892)
- Check hash when downloading jom for test (#899)
- Official installer to check hash when download (#900)
- CI: publish with OIDC (#888)

`v3.2.0`_ (29, January, 2025)
=============================

Fixed
-----
- fix source/doc/examples with qtsdkrepo changes (#857)
- fix WASM and update document (#846, #876)
- fix list-src,doc,examples for >= 6.8.0 (#880)

Added
-----
- Add support for commercial version of Qt (#878)

Changed
-------
- Improve type definitions and stylees (#864, #869)
- Migrate dependency to patch_ng from patch (#875)

`v3.1.21`_ (20, December 2024)
==============================

Fixed
-----
* Handle cases where extensions don't exist(#852)
* Fix computation of archive location for android install(#854)
* Wrong dependency version for py7zr

Added
-----
* Patch additional Qt scripts (#853)
* readme: badge of Codacy code quality dashboard. (#856)

Removed
-------
* CI: wiki creation workflow

`v3.1.20`_ (11, December 2024)
==============================

Fixed
-----
* search for modules in extensions directory (#838)

`v3.1.19`_ (1, December 2024)
=============================

Added
-----
* Support Python 3.13 (#821)

Fixed
-----
* Support Qt 6.8.1, fix the installation failures (#840, #841)
* Fix for arch win64_msvc2022_arm64_cross_compiled (#832)
* Fix for error when installing win64_llvm_mingw for Qt6.7 and 6.8 (#826)

Changed
-------
* Test target version to 6.5.x, 6.6.x, 6.7.x and 6.8.0 (#822)
* CI: change target macos-14 (#827)
* Update document to have appendix to explain special cases (#830)

Deleted
-------
* Drop old syntax (#823)
* Qt version/architecture/modules checking (#748, #807, #812)
* Drop support for Python 3.8

`v3.1.18`_ (3, August 2024)
===========================

Fixed
-----
* Degrade for Qt 6.8.0 src/doc/example (#809, #810)

`v3.1.17`_ (28, July 2024)
==========================

Fixed
-----
* list and install Qt 6.8.0 and windows_arm64(#800)
* installation of android for Qt 6.8.0 (#801)

`v3.1.16`_ (16, June 2024)
==========================

Fixed
-----
* Install Qt for Android 6.7.* (#791)
* Override host/target for src/docs if Qt > 6.7.0 (#776)

Deprecated
----------
* Drop support for python 3.7(#741)

`v3.1.15`_ (4, May 2024)
========================

Fixed
-----
* Fix unintentional broken pyproject.toml

`v3.1.14`_ (27, Apr. 2024)
==========================

Fixed
-----
* Fix binary release CD provisioning

`v3.1.13`_ (13, Apr. 2024)
==========================

Added
-----
- Add support for arm64 architecture on linux desktop (#766)

Changed
-------
- Add Qt 6.6.3 as known version (#773)

Document
--------
- Add example command line that show combinations of sub-commands (#759)

`v3.1.12`_ (2, Mar. 2024)
=========================

Fixed
-----
- Fix generating combination issue with Linux Qt 6.7 (#756,#757)

Added
-----
- Add docs clarifying list-doc and install-doc (#754)

Changed
-------
- Add Qt 6.7(#758)
- Update mingw variations (#758)
- Update IFW version to 47 (#763)
- Update Flake8@7.0.0

`v3.1.11`_ (28, Nov. 2023)
==========================

Fixed
-----
- Patch ``*.prl`` and ``*.pc`` for mingw (#640, #739)

Changed
-------
- Add Qt 6.6.1 as known version (#740)
- chore: Improved CI to catch the problem with incorrect PRL files (#738)
- chore: Update CI execution trigger/schedule (#735)
    - Full tests weekly on master
        - mac, windows and linux
        - Qt 5.12.12, 5.15.14, 6.5.3
        - Python 3.9, 3.10, 3.11 and 3.12
        - check sample app built
    - Change trigger for GitHub actions
        - mac, windows and linux
        - Qt 4.9.9, 6.1.0
        - Python 3.9 and 3.12
        - check qmake works

`v3.1.10`_ (14, Nov. 2023)
==========================

Fixed
-----
- list_* commands ignore base url setting (#731,#732)

Changed
-------
- chore: support build on git export (#730)

`v3.1.9`_ (6, Nov. 2023)
========================

Security
--------
* CVE-2023-32681: Bump requests@2.31.0 (#724)

Changed
-------
* Remove a specific mirror from fallback (#688)
* add ``debug`` extras for test and check (#725)
* Bump pytest-remotedata@0.4.1
* Bump flake8,flake8-isort@6.0.0 (#726)
* docs: change interpreted text to inline literals (#728)

Added
-----
* macOS binary build (#722)
* ``ignore_hash`` and ``hash_algorithm`` options (#684)

`v3.1.8`_ (1, Nov. 2023)
========================

Changed
-------
- Add 6.5.3 and openssl as known versions (#718)
- Docs: remove deprecated configuration description (#714)
- Test: test on python 3.8, 3.9 and 3.11 (#715)
- Docs: Update documentation for ``--autodesktop`` flag (#713)
- Use 'tar' filter when extracting tarfiles (#707)
- Log a warning when aqtinstall falls back to an external 7z extraction tool (#705)
- Bump py7zr@0.20.6(#702)

Fixed
-----
- Fix failed CI (#716)
- Fix installation of win64_msvc2019_arm64 arch (#711)
- Fix ``test_install`` that fails on Python<3.11.4 (#708)
- Fix failing documentation builds (#706)
- Fix: exception when target path is relative (#702)

`v3.1.7`_ (1, Aug. 2023)
========================

Added
-----
Add support for standalone sdktool installation(#677)

Fixed
-----
- Fixed command to check tools_mingw90 (#680)
- Fixed help text for list-tool

Changed
-------
* Add Qt 6.6.0, 6.5.2 and 6.5.1 as known version(#685,#698)
* Default blacklist setting(#689)
* Add test for sdktool(#678)


`v3.1.6`_ (4, May, 2023)
========================

Added
-----
* Add opensslv3 as known module (#674)
* Add code signature for standalone binary

`v3.1.5`_ (30, Mar. 2023)
=========================

Fixed
-----
* Fix failure to install Qt 6.4.3 source and docs on Windows(#665)
* Fix failed .tar.gz extraction in ``install-src`` and ``install-doc`` (#663)

`v3.1.4`_ (25, Mar. 2023)
=========================

Changed
-------
* Add Qt 6.4.3 as known version(#661)
* Catch OSError(errno.ENOSPC) and PermissionError (#657)
* Update security policy


`v3.1.3`_ (2, Mar. 2023)
========================

Changed
-------
* make the message about "unknown" Qt versions and modules
  more friendly and easy to understand (#646,#654)


`v3.1.2`_ (17, Feb. 2023)
=========================

Fixed
-----
* CI: Pin checkout at v3 in all workflows(#649)
* Fix list-qt and install-qt handling of WASM for Qt 6.5.0 (#648)

Changed
-------
* Update combinations.xml (#650)
* Update documentation for ``--autodesktop`` flag (#638)

`v3.1.1`_ (10, Feb. 2023)
=========================

Fixed
-----
* CI: Pin EMSDK version (#641)
* Test: update tox.ini config (#634)
* Fix errors in install-* caused by duplicate modules (#633)


`v3.1.0`_ (5, Dec. 2022)
========================

Fixed
-----
* Support Qt 6.4.1 Android installation (#621,#626,#627)
* Fix URL of Nelson's blog on README

Changed
-------
* Update pyproject.toml and drop setup.cfg
* Standalone binary build with PyInstaller directly(#598)
* Bump dependencies versions
   - py7zr>=0.20.2
   - flake8<6
   - flake8-isort>=4.2.0
* metadata: change link to changelog
* docs: move CHANGELOG.rst into docs/
* Refactoring internals and now check types with mypy

Deprecated
----------
* Drop support for python 3.6


`v3.0.2`_ (26, Oct. 2022)
=========================

* Fix installation of Qt6/WASM arch on windows (#583,#584)
* Docs: allow localization (#588)
* Docs: Add Japanese translation (#595)

`v3.0.1`_ (30, Sep. 2022)
=========================

* Actions: Fix standalone executable upload (#581)
* Actions: Bump versions (#579)
  - pypa/gh-action-pypi-publish@v1
  - actions/setup-python@v4

`v3.0.0`_ (29, Sep. 2022)
=========================

Added
-----
* Automatically install desktop qt when required for android/ios qt installations(#540)

Fixed
-----
* Tolerate empty DownloadArchive tags while parsing XML(#563)
* Fix standalone executable build for windows (#565,#567)

Changed
-------
* Update Security policy
* Update combinations.json(#566)
* CI: now test on MacOS 12(#541)

`v2.2.3`_ (17, Aug. 2022)
=========================

Fixed
-----
* Building standalone executable: aqt.exe (#556,#557)

Added
-----
* Docs: add explanation of ``list-qt --long-modules`` (#555)


`v2.2.2`_ (11, Aug. 2022)
=========================

Added
-----
* Add ``aqt list-qt --long-modules`` (#543,#547)

Fixed
-----
* Fix kwargs passed up AqtException inheritance tree (#550)


`v2.2.1`_ (9, Aug. 2022)
------------------------

Changed
-------
* ``install-qt`` command respect ``--base`` argument option when
  retrieve metadata XML files by making ``MetadataFactory``
  respect ``baseurl`` set. (#545)

`v2.2.0`_ (2, Aug. 2022)
========================

Added
-----
* Add code of conduct (#535)

Changed
-------
* test: prevent use of flake8@5.0 (#544)
* Improve tox and pytest config(#544)
* Properly retrieve folder names from html pages of all mirrors(#520)
* Log: left align the level name (#539)
* Update combinations (#537)
* Introduce Updates.xml data class and parser (#533)
* archives: do not keep update.xml text in field (#534)
* docs: Bump sphinx@5.0 (#524)

Fixed
-----
* Update readthedocs config (#535)
* Fix readme description of list-qt (#527)

Deprecated
----------
* Deprecate setup.py file (#531)

`v2.1.0`_ (14, Apr. 2022)
=========================

Changed
-------
* Change security policy(#506):
  Supported 2.0.x
  Unsupported 1.2.x and before
* Bump py7zr@0.18.3(#509)
* pyproject.toml configuration
  * project section(#507)
  * setuptools_scm settings(#508)
* Use SHA256 hash from trusted mirror for integrity check (#493)
* Update combinations.xml
  * QtDesignStudio generation2 (#486)
  * IFW version (from 42 to 43) change (#495)
  * Support Qt 6.2.4 (#502)
* Update fallback mirror list (#485)

Fixed
-----
* Fix patching of Qt6.2.2-ios(#510, #503)
* Test: Conditionally install dependencies on Ubuntu (#494)

Added
-----
* doc: warn about unrelated aqt package (#490)
* doc: add explanation of --config flag in CLI docs (#491)
* doc: note about MSYS2/Mingw64 environment

Security
--------
* Use secrets for secure random numbers(#498)
* Use defusedxml to parse Updates.xml file to avoid attack(#498)
* Improve get_hash function(#504)
* Check Update.xml file with SHA256 hash (#493)


.. _Unreleased: https://github.com/omergoktas/aqtinstall/compare/v5.0.1...HEAD
.. _v5.0.1: https://github.com/omergoktas/aqtinstall/compare/v5.0.0...v5.0.1
.. _v5.0.0: https://github.com/omergoktas/aqtinstall/compare/v4.6.0...v5.0.0
.. _v4.6.0: https://github.com/omergoktas/aqtinstall/compare/v4.5.2...v4.6.0
.. _v4.5.2: https://github.com/omergoktas/aqtinstall/compare/v4.5.1...v4.5.2
.. _v4.5.1: https://github.com/omergoktas/aqtinstall/compare/v4.5.0...v4.5.1
.. _v4.5.0: https://github.com/omergoktas/aqtinstall/compare/v4.4.3...v4.5.0
.. _v4.4.3: https://github.com/omergoktas/aqtinstall/compare/v4.4.2...v4.4.3
.. _v4.4.2: https://github.com/omergoktas/aqtinstall/compare/v4.4.1...v4.4.2
.. _v4.4.1: https://github.com/omergoktas/aqtinstall/compare/v4.4.0...v4.4.1
.. _v4.4.0: https://github.com/omergoktas/aqtinstall/compare/v4.3.0...v4.4.0
.. _v4.3.0: https://github.com/omergoktas/aqtinstall/compare/v4.2.0...v4.3.0
.. _v4.2.0: https://github.com/omergoktas/aqtinstall/compare/v4.1.1...v4.2.0
.. _v4.1.1: https://github.com/omergoktas/aqtinstall/compare/v4.1.0...v4.1.1
.. _v4.1.0: https://github.com/omergoktas/aqtinstall/compare/v4.0.0...v4.1.0
.. _v4.0.0: https://github.com/omergoktas/aqtinstall/compare/v3.3.0...v4.0.0
.. _v3.3.0: https://github.com/miurahr/aqtinstall/compare/v3.2.1...v3.3.0
.. _v3.2.1: https://github.com/miurahr/aqtinstall/compare/v3.2.0...v3.2.1
.. _v3.2.0: https://github.com/miurahr/aqtinstall/compare/v3.1.21...v3.2.0
.. _v3.1.21: https://github.com/miurahr/aqtinstall/compare/v3.1.20...v3.1.21
.. _v3.1.20: https://github.com/miurahr/aqtinstall/compare/v3.1.19...v3.1.20
.. _v3.1.19: https://github.com/miurahr/aqtinstall/compare/v3.1.18...v3.1.19
.. _v3.1.18: https://github.com/miurahr/aqtinstall/compare/v3.1.17...v3.1.18
.. _v3.1.17: https://github.com/miurahr/aqtinstall/compare/v3.1.16...v3.1.17
.. _v3.1.16: https://github.com/miurahr/aqtinstall/compare/v3.1.15...v3.1.16
.. _v3.1.15: https://github.com/miurahr/aqtinstall/compare/v3.1.14...v3.1.15
.. _v3.1.14: https://github.com/miurahr/aqtinstall/compare/v3.1.13...v3.1.14
.. _v3.1.13: https://github.com/miurahr/aqtinstall/compare/v3.1.12...v3.1.13
.. _v3.1.12: https://github.com/miurahr/aqtinstall/compare/v3.1.11...v3.1.12
.. _v3.1.11: https://github.com/miurahr/aqtinstall/compare/v3.1.10...v3.1.11
.. _v3.1.10: https://github.com/miurahr/aqtinstall/compare/v3.1.9...v3.1.10
.. _v3.1.9: https://github.com/miurahr/aqtinstall/compare/v3.1.8...v3.1.9
.. _v3.1.8: https://github.com/miurahr/aqtinstall/compare/v3.1.7...v3.1.8
.. _v3.1.7: https://github.com/miurahr/aqtinstall/compare/v3.1.6...v3.1.7
.. _v3.1.6: https://github.com/miurahr/aqtinstall/compare/v3.1.5...v3.1.6
.. _v3.1.5: https://github.com/miurahr/aqtinstall/compare/v3.1.4...v3.1.5
.. _v3.1.4: https://github.com/miurahr/aqtinstall/compare/v3.1.3...v3.1.4
.. _v3.1.3: https://github.com/miurahr/aqtinstall/compare/v3.1.2...v3.1.3
.. _v3.1.2: https://github.com/miurahr/aqtinstall/compare/v3.1.1...v3.1.2
.. _v3.1.1: https://github.com/miurahr/aqtinstall/compare/v3.1.0...v3.1.1
.. _v3.1.0: https://github.com/miurahr/aqtinstall/compare/v3.0.2...v3.1.0
.. _v3.0.2: https://github.com/miurahr/aqtinstall/compare/v3.0.1...v3.0.2
.. _v3.0.1: https://github.com/miurahr/aqtinstall/compare/v3.0.0...v3.0.1
.. _v3.0.0: https://github.com/miurahr/aqtinstall/compare/v2.2.3...v3.0.0
.. _v2.2.3: https://github.com/miurahr/aqtinstall/compare/v2.2.2...v2.2.3
.. _v2.2.2: https://github.com/miurahr/aqtinstall/compare/v2.2.1...v2.2.2
.. _v2.2.1: https://github.com/miurahr/aqtinstall/compare/v2.2.0...v2.2.1
.. _v2.2.0: https://github.com/miurahr/aqtinstall/compare/v2.1.0...v2.2.0
.. _v2.1.0: https://github.com/miurahr/aqtinstall/compare/v2.0.6...v2.1.0
