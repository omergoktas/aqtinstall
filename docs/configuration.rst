.. _configuration-ref:

Configuration
=============

``aqtinstall`` can be configured through a configuration file.
A default configuration is stored in ``aqt/settings.ini`` file.

You can specify custom configuration file through ``AQT_CONFIG``
environment variable or "-c" or "--config" command line option.

A file is like as follows:

.. code-block::

    [DEFAULTS]

    [aqt]
    concurrency: 4
    baseurl: https://download.qt.io
    print_stacktrace_on_error: False
    always_keep_archives: False
    archive_download_location: .
    min_module_size: 41

    [requests]
    connection_timeout: 3.5
    response_timeout: 30
    max_retries_on_connection_error: 5
    retry_backoff: 0.1
    max_retries_on_checksum_error: 5
    max_retries_to_retrieve_hash: 5
    connections: 8
    max_mirrors_tested: 8
    hash_algorithm: sha256
    INSECURE_NOT_FOR_PRODUCTION_ignore_hash: False

    [mirrors]
    trusted_mirrors:
        https://download.qt.io
    blacklist:
        http://mirrors.ustc.edu.cn
        http://mirrors.tuna.tsinghua.edu.cn
        http://mirrors.geekpie.club
    fallbacks:
        https://mirrors.ocf.berkeley.edu/qt
        https://ftp.jaist.ac.jp/pub/qtproject
        https://ftp.nluug.nl/languages/qt
        https://mirrors.dotsrc.org/qtproject

    [kde_patches]
    patches:
        0001-toolchain.prf-Use-vswhere-to-obtain-VS-installation-.patch


Settings
--------

The ``[aqt]`` section configures basic behavior.

concurrency:
    ``concurrency`` is a setting how many archives are worked on at once: each is
    downloaded, within ``connections``, and then unpacked.
    It should be a integer value.

baseurl:
    ``baseurl`` is a URL of Qt download site.
    When you have your own Qt download site repository, you can set it here.
    It is as same as ``--base`` option.

print_stacktrace_on_error:
    ``print_stacktrace_on_error`` is either ``True`` or ``False``.
    The ``True`` setting causes a stack trace to be printed to stderr any time
    an error occurs that will end the program.
    The ``False`` setting will hide the stack trace, unless an unhandled
    exception occurs.

always_keep_archives:
    This is either ``True`` or ``False``.
    The ``True`` setting turns on the ``--keep`` option every time you run aqt,
    and cannot be overridden by command line options.
    The ``False`` setting will require you to set ``--keep`` manually every time
    you run aqt, unless you don't want to keep ``.7z`` archives.

archive_download_location:
    This is the relative or absolute path to the location in which ``.7z`` archives
    will be downloaded, when ``--keep`` is turned on.
    You can override this location with the ``--archives-dest`` option.

min_module_size:
    This is the minimum decompressed size, in bytes, of the modules that aqt is permitted to list.
    The authors of aqt have discovered that the Qt repository contains a few mysteriously
    "empty" modules, including the examples modules for *qtlottie* and *qtquicktimeline*.
    These modules consist of a single archive that contains empty directories,
    and they are exactly 40 bytes when uncompressed.
    The authors feel that it is not useful for ``aqt list-*`` to list these empty modules.
    If you want to print these modules with ``aqt list-*``, please feel free to change
    the ``min_module_size`` value to something less than 40.

    This setting has no effect on your ability to install these modules.
    ``aqt install-*`` can will still install them without any warnings.


The ``[requests]`` section controls the way that ``aqt`` makes network requests.

connection_timeout:
    How many seconds ``aqt`` waits for a server to take a connection. ``--timeout``
    takes its place for one run.

response_timeout:
    How many seconds a server may send nothing, before its answer or in the middle
    of a file, until ``aqt`` goes on with the next server. ``--timeout`` takes its
    place for one run.

max_retries:
    Deprecated; please do not use this setting. It has been replaced by the

max_retries_on_connection_error:
    When a server fails, ``aqt`` asks the next one at once. Only where there is no
    next one does it ask the same one again, this many times.

retry_backoff:
    How many seconds ``aqt`` waits before it asks the same server again. It waits
    twice as long each time.
    Setting this value too low will hammer the server, and may result
    in no successful connections at all.

max_retries_on_checksum_error:
    This setting controls how many times ``aqt`` will attempt to download a file,
    in the case of a checksum error.

connections:
    How many connections ``aqt`` has open for downloading at once, all of them
    to one server. An archive gets one for every 4 MiB of its size: a large
    archive takes them all and downloads alone, each connection fetching one
    part of the file after another, and small archives take one each and
    download side by side. So a line that drops costs the one large archive
    under way, or a few small ones. A server that does not hand out parts of a
    file gets one connection for each archive. Default is ``8``.

max_mirrors_tested:
    When Qt's server sends a download on to a mirror, it also knows the other
    mirrors that hold the file. For an archive large enough that it costs
    nothing, ``aqt`` first finds the best of them: each connection fetches its
    first part of the file from a different mirror, the one the server chose
    and the next ones on its list, this many at most. The mirror with the most
    bandwidth then serves the rest of the archive alone. A mirror that slows down
    well below its own earlier pace, or fails, is left for the next best one: for
    this file when it answered with an error, such as 404, and for the rest of the
    run when it cannot be reached. What ``aqt`` learns of the mirrors holds for
    every further archive of the install, whatever its size, which then goes to
    the best mirror straight away. The finished archive is
    checked against the checksum from the ``trusted_mirrors``, as every
    download is. The same number limits how many mirrors are asked for a file
    when one answers with an error. Set it to ``1`` to stay with the mirror the
    server chose. Default is ``8``.

hash_algorithm:
    This is either ``sha256``, ``sha1`` or ``md5``. ``sha256`` is the only safe 
    value to use here. Default is ``sha256`` if not set.
    See also ``trusted_mirrors`` setting.

INSECURE_NOT_FOR_PRODUCTION_ignore_hash:
    This is either ``True`` or ``False``.
    The ``True`` setting disables hash checking when downloading files. Although
    this is not recommended, this may help when hashes are not available.
    ``aqt`` then also takes a mirror's word that a file does not exist, since it may have
    no way to Qt's own server.
    The ``False`` setting will enforce hash checking. This is highly recommended
    to avoid corrupted files.


The ``[mirrors]`` section is a configuration for mirror handling.

trusted_mirrors:
    ``trusted_mirrors`` is a list of URLs that you trust to provide accurate
    checksums for all downloaded archives.
    This is a security feature; please do not change this value unless you know
    what you're doing!

    ``aqtinstall`` downloads all checksums from mirrors in this list.
    These checksums are used to verify that every other file that ``aqtinstall``
    downloads is, in fact, the correct file, and not a corrupt or malicious copy
    of the file.
    You may need to modify this list if the default mirrors are unreachable,
    or if you do not trust that they have not been compromised.

    ``aqtinstall`` can safely download archive files from the fallback mirror
    list, and ensure that they are not malicious files, by checking them against
    the checksums downloaded from the ``trusted_mirrors`` list.
    ``aqtinstall`` uses the SHA-256 algorithm to perform this check.

    Alternatively, you can set ``AQT_MIRRORS_TRUSTED_MIRRORS`` as an environment
    variable, which will override any value in ``settings.ini``.

blacklist:
    It is a list of URL where is a problematic mirror site.
    Some mirror sites ignore a connection from IP addresses outside of their preferred range.
    It will cause connection error or connection timeout.
    There are some known mirror sites in default.
    If you are not happy with the default sites,
    you can override them with custom settings.

    Alternatively, you can set ``AQT_MIRRORS_BLACKLIST`` as an environment
    variable, which will override any value in ``settings.ini``.

fallbacks:
    The mirrors that ``aqt`` asks when ``baseurl`` fails, in the order of this list,
    until one works. The files are checked against the checksums of ``trusted_mirrors``.
    You can find a list of mirrors at: https://download.qt.io/static/mirrorlist/

    Alternatively, you can set ``AQT_MIRRORS_FALLBACKS`` as an environment
    variable, which will override any value in ``settings.ini``.


Logging
-------

``aqtinstall`` prints its messages to the terminal, and writes no log file
unless it is asked to.

``AQT_LOG_FILE``:
    Set this environment variable to the path of a file to have a detailed log
    written there as well:

    .. code-block:: console

        $ AQT_LOG_FILE=aqtinstall.log aqt install-qt linux desktop 6.8.0

``LOG_CFG``:
    Set this environment variable to the path of a logging configuration file
    to replace the whole logging setup, such as the level of each logger or the
    format of a message. The file follows the format of Python's
    ``logging.config.fileConfig()``; the default one is ``aqt/logging.ini``.
    Such a file is used as it is, a log file it names included. ``AQT_LOG_FILE``
    applies to its handler named ``file`` too: a path replaces the path of that
    handler's log file and keeps its other arguments, and an empty value leaves
    the handler out. A file without a handler of that name is used as it is,
    with a warning.
