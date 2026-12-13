Another Qt installer (aqt)
==========================

A command-line alternative to the official graphical Qt installer, for CI and terminal use.
It downloads and installs prebuilt Qt binaries, add-on modules, documentation, examples, sources,
tools, and Qt Creator directly from Qt's download mirrors.

This is Ömer Göktaş's fork of `aqtinstall`_, kept and versioned independently from 4.0.0 on.
It is not published on PyPI.

.. note::
    Qt packages are served by The Qt Company and its mirrors, which may remove end-of-support
    versions at any time.

.. warning::
    This project is not affiliated with The Qt Company or The Qt Project. Please do not contact
    them for support with aqtinstall.


Install
-------

Standalone binary (no Python required)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Download the executable for your platform from `Releases`_:

- Linux: ``aqt-linux-amd64``, ``aqt-linux-arm64`` (built on Rocky Linux 9.0, glibc 2.34+)
- macOS: ``aqt-macos-amd64``, ``aqt-macos-arm64``
- Windows: ``aqt-windows-amd64.exe``, ``aqt-windows-arm64.exe``

Make it executable and put it on your ``PATH`` (or run it directly):

.. code-block:: console

    # Linux / macOS
    chmod +x aqt-macos-arm64
    mv aqt-macos-arm64 /usr/local/bin/aqt
    aqt version

.. code-block:: console

    # Windows
    .\aqt-windows-amd64.exe version

From source (Python 3.12+ and git)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: console

    pipx install git+https://github.com/omergoktas/aqtinstall@v4.5.0

Or with ``pip``:

.. code-block:: console

    pip install git+https://github.com/omergoktas/aqtinstall@v4.5.0

If you use `mise`_, you can also install Qt or Qt Creator through `mise-qt`_ and
`mise-qt-creator`_, or fetch a release binary directly with the ``github:omergoktas/aqtinstall``
backend.


Usage
-----

Query available architectures and modules for a Qt version:

.. code-block:: console

    aqt list-qt windows desktop --arch 6.12.1
    aqt list-qt windows desktop --modules 6.12.1 win64_msvc2022_64

Install Qt with add-on modules into a target directory:

.. code-block:: console

    aqt install-qt windows desktop 6.12.1 win64_msvc2022_64 -m qtimageformats -O C:/Qt

Install documentation for that version:

.. code-block:: console

    aqt install-doc windows 6.12.1 -O C:/Qt

Inspect or uninstall Qt builds and individual modules:

.. code-block:: console

    aqt list-installed -O C:/Qt
    aqt uninstall-qt windows desktop 6.12.1 win64_msvc2022_64 -m qtimageformats -O C:/Qt

Install a mobile build against a specific desktop host Qt:

.. code-block:: console

    aqt install-qt all_os android 6.12.1 android_arm64_v8a --host-folder msvc2022_arm64 -O C:/Qt

List or install prebuilt Qt Creator releases:

.. code-block:: console

    aqt list-qtcreator
    aqt install-qtcreator mac 21.0.0 -O ~/QtCreator

Run ``aqt <command> --help`` for all options.

.. note::
    aqt does not modify your environment variables (such as ``PATH`` or ``QT_PLUGIN_PATH``), so
    multiple Qt versions can coexist cleanly.


What's different from upstream
------------------------------

Compared with upstream `miurahr/aqtinstall`_, this fork adds and changes the following:

- **Six-platform standalone binaries:** Every release ships PyInstaller executables for Linux,
  macOS, and Windows on both AMD64 and ARM64.
- **Qt Maintenance Tool patching:** Post-install patching covers desktop, cross-compiled, and
  ``--noarchives`` add-on installs (``qt.conf``, ``target_qt.conf``, CMake and ``.pri`` files,
  ``qt-cmake`` wrappers, ``.prl``/``.pc``/``.la`` files, and Unix execute bits), pointing
  ``qt.conf`` and ``target_qt.conf`` at ``Docs/Qt-<version>`` and ``Examples/Qt-<version>`` only
  when those folders exist.
- **Faster, resumable, cacheable installs:** Picks the fastest mirror and downloads large archives
  over multiple connections; skips already-installed archives so interrupted runs resume and adding
  modules downloads only the new ones; ``--keep --archive-dest <dir>`` reuses checksum-verified
  local archives as a download cache.
- **Inspect and uninstall:** Adds ``aqt list-installed`` and ``aqt uninstall-qt`` (full builds or
  individual modules), and lets ``install-qt`` and ``uninstall-qt`` accept a Qt build's folder name
  (such as ``gcc_arm64``) in place of host and architecture.
- **Explicit host kit for cross builds:** ``install-qt --host-folder <folder>`` names the desktop
  host Qt used by Android, iOS, and WebAssembly builds instead of guessing.
- **Qt Creator support:** Adds ``aqt list-qtcreator`` and ``aqt install-qtcreator`` for prebuilt Qt
  Creator packages from ``official_releases`` and ``archive``.
- **Stricter defaults and clean home directory:** Fails if an ``Updates.xml`` checksum cannot be
  downloaded (override with ``--UNSAFE-allow-missing-hash``), pins every direct and transitive
  Python dependency, requires Python 3.12+, writes no ``aqtinstall.log`` unless ``AQT_LOG_FILE`` is
  set, and creates nothing in the home directory.

See the `ChangeLog`_ for the full release history.


Documentation
-------------

- CLI reference and guides: `docs/`_ (and upstream's `Read the Docs`_ for shared base commands)
- Release notes: `ChangeLog`_


Requirements
------------

Only needed when installing from source (standalone binaries bundle Python and all dependencies):

- **Python:** 3.12 or newer (tested on 3.12 and 3.14)
- **Operating Systems:** Linux, macOS, Windows
- **Dependencies:** pinned in ``pyproject.toml``


License and copyright
---------------------

This program is distributed under the MIT license.

Qt SDK and its related files are under their own licenses. When using aqtinstall, you agree to Qt's
licenses. **aqtinstall installs the Qt SDK under its open-source (L)GPL terms.**

For details, see `Qt Licensing`_ and `Licenses used in Qt 6`_.


History
-------

This program originated in the Kaidan project under the name `qli-installer`_, and was extended by
the `aqtinstall`_ project.


.. _`aqtinstall`: https://github.com/miurahr/aqtinstall
.. _`miurahr/aqtinstall`: https://github.com/miurahr/aqtinstall
.. _`Releases`: https://github.com/omergoktas/aqtinstall/releases
.. _`mise`: https://mise.jdx.dev
.. _`mise-qt`: https://github.com/omergoktas/mise-qt
.. _`mise-qt-creator`: https://github.com/omergoktas/mise-qt-creator
.. _`ChangeLog`: docs/CHANGELOG.rst
.. _`docs/`: docs/
.. _`Read the Docs`: https://aqtinstall.readthedocs.io/en/latest/
.. _`Qt Licensing`: https://doc.qt.io/qt-6/licensing.html
.. _`Licenses used in Qt 6`: https://doc.qt.io/qt-6/licenses-used-in-qt.html
.. _`qli-installer`: https://lnj.gitlab.io/post/qli-installer
