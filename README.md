# <img src="artifactpool-logo-bitcoin-block.png" width="280" alt="ArtifactPool">

artifactPool is a Stratum V1 server that lets a Bitaxe or another compatible
Bitcoin miner replay previously solved blocks. It verifies the miner's work and
records a **rediscovery** when the submitted fields reproduce the exact
historical block header. Use it to test mining hardware or explore Bitcoin
proof of work. The pool serves historical jobs only. It never broadcasts blocks
or calls `submitblock`.

## Install and run

With Python 3.9 or later, run these commands from a checkout of the repository.

```shell
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
artifact-pool --artifact artifacts/block-845123.json --version-mask 0000e000
```

Open the [dashboard](http://127.0.0.1:8080/) on the pool host. The example
serves one bundled block using the Gamma 601 version mask. It runs without a
Bitcoin node. Use `artifact-pool --empty-catalog` instead to wait for a catalog
from the dashboard.

## Connect a miner

Open **Miners** and copy the pool URL, or enter the individual fields in AxeOS.
Use the pool computer's LAN IP address or hostname for the Stratum host.

| Miner setting | Value |
| --- | --- |
| Pool URL | `stratum+tcp://POOL_HOST:3333` |
| Stratum host and port | `POOL_HOST` and `3333` by default |
| Protocol | Stratum V1 |
| Worker name | Any nonempty name, such as `bitaxe-01`. Use a different name per miner for separate stats. |
| Password | `x` |
| TLS | Off |

The pool uses plaintext Stratum and accepts arbitrary miner passwords. Keep its
Stratum listener on a trusted network. With a miner connected, **Overview**
shows the current artifact and recent finds. **Artifacts** shows catalog
progress and saved rediscoveries.

## Build a catalog in the dashboard

1. Under **Settings → Bitcoin node**, choose **Electrum server** or
   **Bitcoin Core RPC**.
   - **Electrum** takes `HOST[:PORT]`. Enable **Use TLS** when your endpoint
     uses TLS. With no port specified, artifactPool uses 50001 for plaintext
     or 50002 for TLS. Enter the actual port if your server uses a different
     one. The dashboard verifies TLS certificates.
   - **Bitcoin Core** takes an HTTP(S) RPC URL such as `http://127.0.0.1:8332`.
     Provide a cookie path on the pool host, or `BITCOIN_RPC_USER` and `BITCOIN_RPC_PASSWORD` in the pool
     process's environment. The node must have the requested blocks available.
2. Choose **Test connection**, then **Save node**. Catalog searches use
   read-only calls to the configured mainnet node.
3. Under **Block search**, enter a start height. Leave **End height** blank
   to use the node's tip at the start of the search. **Nonce byte maximum**
   defaults to 4 for the Gamma 601 profile. **Maximum artifacts** defaults to
   100 and can be left blank to use the full height range.
4. Choose **Start search**, then **Use catalog** when the search completes.
   The current jobs continue during the search. Activating the result
   reconnects miners and uses the Gamma 601 profile.

For a one-block search, enter `845123` as both heights and keep the default
nonce filter. See [Theory of operation](docs/theory-of-operation.md) for how
the Gamma 601 profile selects blocks and where hardware compatibility varies.

## Configure the pool

| Option | Behavior |
| --- | --- |
| `--artifact PATH` | Serve one artifact. A bare `artifact-pool` defaults to `artifacts/block-845484.json`. |
| `--catalog PATH` | Rotate through the entries in a saved `catalog.json`. |
| `--empty-catalog` | Wait for a web catalog when none is saved. Use a fresh `--web-config PATH` for an independent setup. |
| `--host ADDR` / `--port PORT` | Set the Stratum listener. The default is `0.0.0.0:3333`. |
| `--miner-host HOST` | Override the miner-facing host displayed in the dashboard. |
| `--dashboard-host ADDR` / `--dashboard-port PORT` | Set the dashboard listener. The default is `127.0.0.1:8080`. |
| `--difficulty N` | Set the Stratum share difficulty. The default is 256. |
| `--rotation-seconds N` / `--catalog-mode loop\|once` | Set the timeout and whether the catalog repeats. Defaults are 10 seconds and `loop`. |
| `--no-advance-on-rediscovery` | Keep serving the current job until its timeout after a find. |
| `--version-mask HEX` / `--version-bits-mode MODE` | Set version rolling for CLI-selected sources. Defaults are `00000000` and `bip310`. For a Gamma 601 catalog, use `0000e000` and `bip310`. Web-built catalogs use these Gamma settings automatically. |

Catalog rotation starts when the pool sends the job to a subscribed,
authorized miner. A rediscovery normally advances the pool immediately.
Use `artifact-pool --help` for the full list of flags.

The saved active web catalog takes precedence over the startup source on
restart. In **Settings**, use **Restore startup catalog** to switch back,
or **Clear active catalog** if the pool started empty. Use `--no-dashboard`
for CLI-only serving from `--artifact` or `--catalog`.

`--web-config PATH` defaults to `var/operator.json`. Web catalogs are stored
beside that file in `operator.catalogs`. The dashboard saves stats in
`artifactpool-stats.sqlite3` alongside the config. Use `--stats-db PATH` to
choose a different database or to enable persistent stats in CLI-only mode.

Settings require a localhost browser connection. For remote management, use
SSH to forward the dashboard port and open the forwarded localhost address.

```shell
ssh -N -L 8080:127.0.0.1:8080 user@pool-host
```

## Command-line tools

The CLI can build a catalog from an Electrum endpoint and serve it in a
separate process. Use `--electrum-tls` for TLS servers (port 50002 by
default when no port is given).

```shell
artifact-catalog --electrum-server electrum.example:50001 \
  --output-dir var/catalog-gamma601 --start-height 845123 --max-artifacts 100

artifact-pool --catalog var/catalog-gamma601/catalog.json \
  --version-mask 0000e000 --no-dashboard --stats-db var/artifactpool-stats.sqlite3
```

`artifact-import` creates a single verified artifact from a Bitcoin Core node,
an Electrum server, or raw serialized block hex. Use `--raw-file` to import
the included test fixture directly.

```shell
artifact-import --raw-file tests/fixtures/block_845484.hex \
  --height 845484 --output var/block-845484.json
```

Use `artifact-import --help` for node connection and input options. Use
`artifact-stats --database var/artifactpool-stats.sqlite3` to print saved worker
totals.
