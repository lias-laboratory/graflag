CLI Reference
=============

``graflag`` is a thin client: every command acts on the Swarm manager over SSH,
except ``devcluster``, which runs the development cluster on this machine, and
``mcp``, which serves the other commands to an AI agent. The
command comes first, then its options::

    graflag COMMAND [OPTIONS]

Two options apply to every command:

- ``-c, --config FILE`` -- use this configuration file (see :doc:`quickstart`
  for the default order)
- ``-v, --verbose`` -- debug logging, and a traceback on unexpected errors

Cluster
-------

setup
~~~~~

Configure the client and prepare the cluster::

    graflag setup [--reconfigure]

The first run asks for the connection details and stores them in
``~/.config/graflag/config.env``. Every run then initialises the Swarm on the
manager, joins the workers listed in ``hosts.yml``, starts the image registry,
and prints the resulting status.

- ``--reconfigure`` -- ask for the connection details again

status
~~~~~~

Show the nodes, the running services and the contents of the shared
directory::

    graflag status

Experiments
-----------

run
~~~

Run a method on a dataset::

    graflag run -m METHOD -d DATASET [--build [--force-rm]] [--no-gpu] [--exclusive]
                [--params KEY=VALUE ...] [--tag TAG] [--keep-service]
    graflag run --from-config service_config.json [--params KEY=VALUE ...]

``run`` is blocking: after deploying the service it follows the method's output
until the run ends. Ctrl-C detaches and leaves the run going.

- ``-m, --method`` -- method name
- ``-d, --dataset`` -- dataset name
- ``-b, --build`` -- build the image and push it to the registry first.
  Without it, the image already in the registry runs
- ``--force-rm`` -- with ``--build``, remove the build's intermediate containers
  even if the build fails. Without it a failed build leaves its last container,
  and every layer under it, on the manager
- ``--no-gpu`` -- schedule without reserving a GPU; a method that declares
  ``_GPU`` gets ``-1``, which means CPU, and the container cannot see the
  node's GPU (``NVIDIA_VISIBLE_DEVICES=void``), which another task may hold
- ``--exclusive`` -- also reserve one CPU more than half of the largest
  node, so that no two exclusive runs share a node. Swarm counts only
  reservations: a run started without it can still land beside an exclusive
  one, so a campaign that wants every run alone passes it for all of them.
  With ``--no-gpu`` this keeps a CPU method alone on its node without holding
  the GPU. It is refused when the smallest active node has too few CPUs to
  hold one, and recorded in ``service_config.json``; ``--no-exclusive``
  overrides the recorded choice on a replay
- ``-p, --params KEY=VALUE ...`` -- override parameters, named without the
  leading underscore their ``.env`` uses
- ``-t, --tag`` -- image tag (default: ``latest``, or the recorded one with
  ``--from-config``)
- ``--keep-service`` -- leave the finished Swarm service in place, for
  ``docker service ps``; by default it is removed when the run ends
- ``--from-config FILE`` -- replay a run from its ``service_config.json``, copied
  from the experiment's directory with ``graflag copy --from-remote``. The
  method, the dataset, the parameters, the image tag, the GPU choice and
  ``--exclusive`` come from the file; options given on the command line
  override them

logs
~~~~

Show a run's output::

    graflag logs -e EXPERIMENT [-f] [--tee FILE]

- ``-f, --follow`` -- stream until the run ends
- ``--tee FILE`` -- also write the output to a file

Once the service is gone, the output comes from the experiment's
``method_output.txt``.

stop
~~~~

Stop a running experiment and remove its service::

    graflag stop -e EXPERIMENT [--rm]

- ``--rm`` -- also delete the experiment directory

evaluate
~~~~~~~~

Compute metrics and plots for a finished run::

    graflag evaluate -e EXPERIMENT

The results go to the experiment's ``eval/`` directory.

.. _cli-verify:

verify
~~~~~~

Check that a finished, evaluated run published a result worth believing::

    graflag verify -e EXPERIMENT [--json]

``completed`` means the method exited 0 and wrote a ``results.json`` that
parses; it does not mean the numbers are the method's. ``verify`` checks the
part that does not depend on what the method computes: scores and ground truth
of the same length, both classes present, scores that vary, the scored split
declared as the test split, and the AUC ``evaluate`` computed equal to the one
the method reported for itself. Each finding is printed as ``[OK]``, ``[WARN]``
or ``[ERROR]``; the command exits 1 if any check failed. Run ``evaluate``
first -- without ``eval/evaluation.json`` there is nothing to compare against.

- ``--json`` -- also print the summary the checks read (counts, AUCs, split;
  never the scores)

This is the last gate of :doc:`method integration <AGENT_SKILL>`. The skill's
``scripts/verify_run.py`` is the same check under its old name.

.. _cli-sweep:

sweep
~~~~~

Run a matrix of experiments end to end -- run, evaluate, verify -- and append
one JSON line per finished job to a records file::

    graflag sweep --matrix sweep.json --out runs.jsonl [--workers N] [--timeout-s S]
    graflag sweep --matrix sweep.json --out runs.jsonl --resume [--since STAMP]

The matrix names methods, datasets and seeds, with defaults for every job and
overrides per method::

    {"methods": ["taddy", "strgnn", "dynwalk"],
     "datasets": ["snap_uci_inj10", "snap_btc_alpha_inj10"],
     "seeds": [0, 1, 2, 3, 4], "gpu": true, "build": true, "timeout_s": 14400,
     "label": "track", "method_options": {"dynwalk": {"gpu": false, "exclusive": true}}}

A list of jobs (``{"method", "dataset", "params", "gpu", ...}``) works as well.
The rules are the ones GraFlag's own benchmark campaigns ran under:

- every method and dataset must exist on the share, or nothing starts;
- a pair outside the method's ``SUPPORTED_DATASETS`` is recorded as skipped;
- ``timeout_s`` (or ``--timeout-s``) counts *running* time: a run waiting for a
  GPU is not charged for the wait, and one over its limit is stopped and
  recorded as timed out;
- a pair's first seed runs first, and if it runs out of time, GPU memory or
  host memory, the pair's other seeds are recorded as skipped;
- with ``"build": true`` each image is built once, by its first job; the
  image's other jobs start as soon as that run's service exists;
- ``--resume`` continues an interrupted sweep: jobs the records file already
  holds are skipped, and runs the interrupted sweep left on the cluster are
  adopted instead of launched again (``--since`` gives the earliest experiment
  stamp when the records hold none yet). Without ``--resume`` a records file
  that already holds rows is refused;
- while ``RECORDS.drain`` exists, workers take no new job, for a restart that
  leaves nothing behind.

A failed job is recorded with its error and the sweep goes on. Each record
holds the run's status, run and evaluation times, ``verify``'s counts and
findings, and for a failed run whether it ran out of GPU or host memory.

list
~~~~

::

    graflag list methods
    graflag list datasets
    graflag list experiments
    graflag list services

Housekeeping
------------

cleanup
~~~~~~~

Remove the Swarm services of finished runs::

    graflag cleanup [--dry-run] [-e EXPERIMENT]

Only finished runs are touched, and a service is kept when the run could not be
diagnosed without it (no ``method_output.txt``, and no error recorded in
``status.json``).

- ``--dry-run`` -- report what would be removed
- ``-e`` -- only this experiment

clear
~~~~~

Reclaim storage that nothing owns any more: experiments whose method is gone,
datasets used only by those experiments, images and registry repositories no
method owns, and stray directories at the root of the share. A directory the
share's own git checkout tracks (a clone of graflag-shared has ``tests/``) is
part of the checkout, never a stray::

    graflag clear [--apply] [--share] [--images] [--gc] [--local-copies]

Without ``--apply`` it only reports; the report and the applied run list the
same items.

- ``--apply`` -- remove what is reported
- ``--share`` -- limit the sweep to the shared directory
- ``--images`` -- limit the sweep to images and registry repositories. Neither
  flag, or both, sweeps everything
- ``--gc`` -- with ``--apply``, also garbage-collect the registry's blobs.
  Deleting a repository alone frees no disk. The registry is stopped for the
  duration, because collecting from a live registry makes later pushes skip
  layers that no longer exist
- ``--local-copies`` -- also remove the manager's own copy of a method image
  when the registry serves the same digest and no container or running build
  uses it. Every build leaves one behind, and tasks pull from the registry, so
  on a full catalogue it is the manager's disk that fills first. Off by
  default: the next ``--build`` of that method starts from the build cache
  instead of the image. The evaluator image is always kept

An applied run reports the change in free space measured on the manager, not
the sum of the removed images' sizes, which counts base layers that images
still on disk share.

Files
-----

copy
~~~~

Copy files between the client and the shared directory (rsync over SSH)::

    graflag copy -s SOURCE [SOURCE ...] --dest DEST [--from-remote]

rsync semantics apply: ``dir`` copies the directory itself into ``DEST``,
``dir/`` copies its contents. Remote paths are relative to the shared
directory. ``--dest`` has no short form, since ``-d`` is ``--dataset``.

- ``--from-remote`` -- copy from the cluster to the client
- ``-r`` -- accepted for compatibility; directories are always copied
  recursively

sync
~~~~

Copy a method or a library directory to the shared directory::

    graflag sync [--path DIR] [--lib]

A method directory (the working directory by default) goes to
``methods/<METHOD_NAME>``, as named in its ``.env``; with ``--lib`` the
directory goes to ``libs/<name>``. ``sync`` adds and overwrites but never
deletes: remove a file on the share by hand when you remove it locally. A synced
library reaches a method only when its image is rebuilt with ``--build``.

Interfaces
----------

gui
~~~

Start the web dashboard::

    graflag gui [--host HOST] [--port PORT] [--debug]

- ``--host`` -- address to bind (default: ``0.0.0.0``)
- ``--port`` -- port (default: ``5000``)
- ``--debug`` -- Flask debug mode

The dashboard has no authentication. See :doc:`gui`.

mcp
~~~

Serve GraFlag to an AI agent over the Model Context Protocol, on stdio::

    graflag mcp [--config FILE]

Needs the optional SDK: ``pip install "graflag[mcp]"`` (Python 3.10+). The
command is meant to be started by an MCP client, not typed; for Claude Code::

    claude mcp add graflag -- graflag mcp

See :doc:`MCP`.

devcluster
~~~~~~~~~~

Deploy or remove the local development cluster::

    graflag devcluster --hosts hosts.yml [--pubkey ~/.ssh/id_ed25519.pub]
    graflag devcluster --down

- ``--hosts`` -- the ``hosts.yml`` describing the cluster (required to deploy)
- ``--pubkey`` -- public key the nodes will trust (default:
  ``~/.ssh/id_ed25519.pub``)
- ``--down`` -- stop and remove the cluster and its volumes

See :doc:`devcluster`.

graflag-data
------------

A separate command, installed with ``pip install ./libs/graflag_data`` on the
machine that holds the shared directory. It downloads dataset files from their
original sources::

    graflag-data list              # every dataset and whether it is ready
    graflag-data status            # what is missing; exits non-zero if anything is
    graflag-data fetch [DATASET] [--force]
    graflag-data verify            # re-hash files against metadata.json

``graflag run`` fetches its own dataset, so this is only needed to fetch ahead
of time.
