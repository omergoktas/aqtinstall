:tocdepth: 2

.. _installation:

Installation
============

Standalone binary
-----------------

Download the binary for your platform from `GitHub releases`_ (no Python required).

.. _`GitHub releases`: https://github.com/omergoktas/aqtinstall/releases


Requirements (from source)
--------------------------

- Minimum Python version: 3.12

- Tested Python versions: 3.12, 3.14

- Direct dependencies: requests, py7zr, semantic-version, patch-ng, texttable, bs4, defusedxml, humanize
  (all direct and transitive dependencies are pinned in ``pyproject.toml``)


Install from source
-------------------

This fork is not published on PyPI. Install a tagged release with ``pip``:

.. code-block:: bash

    $ pip install git+https://github.com/omergoktas/aqtinstall@v4.5.0


Command changes
===============

From version 2.0.0, sub commands are changed.
The previous versions of these sub commands have been retained for backwards
compatibility, but are no longer recommended.

+------------------+---------------------+----------------------------+
| New sub commands | Legacy sub commands |  Note                      |
+==================+=====================+============================+
| install-qt       | install             | Version moved after target |
+------------------+---------------------+----------------------------+
| install-tool     | tool                | Arguments are changed      |
|                  |                     |                            |
|                  |                     | New syntax doesn't take    |
|                  |                     | version                    |
+------------------+---------------------+----------------------------+
| install-example  | examples            | Version moved after target |
|                  |                     |                            |
|                  |                     | Caution with last (s)      |
+------------------+---------------------+----------------------------+
| install-src      | src                 | Version moved after target |
|                  |                     |                            |
|                  |                     | New command only can       |
|                  |                     | take --kde option          |
+------------------+---------------------+----------------------------+
| install-doc      | doc                 | Version moved after target |
+------------------+---------------------+----------------------------+
|                  | list                | Legacy list commands are   |
|                  |                     | removed.                   |
+------------------+---------------------+----------------------------+
| list-qt          |                     |                            |
+------------------+---------------------+----------------------------+
| list-tool        |                     |                            |
+------------------+---------------------+----------------------------+
