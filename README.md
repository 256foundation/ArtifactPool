# artifactPool

artifactPool is an experimental Stratum V1 server that gives ordinary Bitcoin
mining hardware previously solved blocks as mining jobs. A Bitaxe or another
unmodified Stratum miner can connect to artifactPool, reconstruct a historical
block header, search it normally, and submit the already-known winning nonce.

The project is intended as a proof-of-work replay environment, hardware test,
and educational tool. It does not mine the current chain, relay blocks, or call
`submitblock`.

## Feasibility

This can work without knowing the original pool's Stratum extranonce layout.
The original `extranonce1`, `extranonce2`, and `extranonce2_size` are not stored
in a block, but their boundaries are also not part of Bitcoin consensus. What
is committed to the block is the complete coinbase transaction and the Merkle
root derived from it.

artifactPool can invent a new Stratum split as long as the concatenated bytes
reproduce the historical coinbase exactly:

```text
coinbase = coinbase1 || extranonce1 || extranonce2 || coinbase2
```

The core invariant is:

```text
coinbase1 || server_extranonce1 || winning_extranonce2 || coinbase2
    == historical stripped coinbase transaction
```

When that is true, the miner reconstructs the historical coinbase TXID. Folding
that TXID through the historical coinbase Merkle branch produces the historical
Merkle root. With the original version, previous-block hash, time, difficulty
bits, and nonce, the result is the exact historical 80-byte header.

This is a replay of a solved block header, not a replay of the original pool's
Stratum session.

## How Stratum reconstructs the header

For each job, a Stratum V1 miner performs the equivalent of:

```text
coinbase_txid = SHA256d(
    coinbase1 || extranonce1 || extranonce2 || coinbase2
)

merkle_root = fold(coinbase_txid, merkle_branch)

header =
    version || prevhash || merkle_root || ntime || nbits || nonce
```

The server therefore needs the complete historical block, not only its header.
The header does not contain enough information to reconstruct the coinbase or
the coinbase Merkle branch.

Relevant references:

- [Bitcoin block headers and Merkle trees](https://developer.bitcoin.org/reference/block_chain.html)
- [Bitcoin mining and Stratum job construction](https://developer.bitcoin.org/devguide/mining.html)
- [Stratum V1 message reference](https://reference.cash/mining/stratum-protocol)
- [Bitcoin Core `getblock` RPC](https://bitcoincore.org/en/doc/25.0.0/rpc/blockchain/getblock/)

## Creating a synthetic extranonce split

Let the historical stripped coinbase be decomposed as:

```text
C = P || E1 || E2* || S
```

artifactPool can advertise:

```text
coinbase1        = P
extranonce1      = E1
extranonce2_size = len(E2*)
coinbase2        = S
```

When the miner uses `E2*`, it reconstructs `C` byte-for-byte. The split should
preferably be placed inside the coinbase input's `scriptSig`, where extranonce
data conventionally lives. This avoids relying on miners accepting a split in
another transaction field.

For Bitaxe compatibility, the preferred strategy is:

1. Find a `00` byte in the historical coinbase `scriptSig`, after any required
   BIP34 block-height prefix.
2. Use one byte for `extranonce2`, making `extranonce2_size` equal to `1`.
3. Put a short, fixed sequence immediately before it in `extranonce1`.
4. Put all preceding bytes in `coinbase1` and all following bytes in
   `coinbase2`.

This makes the winning extranonce2 equal to `00`, which current ESP-Miner uses
for the first ASIC job generated from a new `mining.notify`.

If there is no suitable zero byte, any byte can be selected. With a one-byte
extranonce2 space, a miner that increments extranonce2 will reach it within at
most 256 work iterations.

An `extranonce2_size` of zero would eliminate this dimension entirely, but it
should only be an optional compatibility mode because some mining software may
reject a zero-length extranonce2.

## Current Bitaxe behavior

The current ESP-Miner implementation is favorable to this experiment:

- It resets its extranonce2 counter to zero for each new Stratum job.
- It generates extranonce2 from an incrementing local counter.
- It sets the ASIC job's starting nonce to zero.
- It submits a result when the calculated share difficulty meets the pool
  difficulty.

These behaviors can be seen in the upstream
[job creation code](https://github.com/bitaxeorg/ESP-Miner/blob/d554968b3b2f7ed56bcd9656ad0b8c62b86456f4/main/tasks/create_jobs_task.c),
[mining helpers](https://github.com/bitaxeorg/ESP-Miner/blob/d554968b3b2f7ed56bcd9656ad0b8c62b86456f4/components/stratum/mining.c),
and [ASIC setup](https://github.com/bitaxeorg/ESP-Miner/blob/d554968b3b2f7ed56bcd9656ad0b8c62b86456f4/components/asic/asic.c).

The synthetic split therefore puts the exact historical coinbase in the first
internal ASIC job. Real BM1370 testing also showed that its stock nonce engine
does not return every possible 32-bit value for a given controller and register
configuration. Artifact selection must account for the nonce values actually
reachable by the target model and firmware.

## Control version rolling

The historical block version must be reproduced exactly. Current ESP-Miner
requests BIP310 version rolling when it connects and initializes supported ASICs
with a default rolling mask.

Strict replay can reply to `mining.configure` with a successful zero mask:

```json
{
  "id": 1,
  "result": {
    "version-rolling": true,
    "version-rolling.mask": "00000000"
  },
  "error": null
}
```

On a Gamma 601 with an ESP-Miner v2.11 a zero mask produced
no ASIC tickets. The successful profile uses a small contiguous mask beginning
at BIP320 bit 13. The notified base version has those bits cleared, so the exact
historical version is one of the first few roll positions. For block 845,123,
mask `0000e000` puts the winning version at roll position four.

The server must also send the historical `ntime` unchanged. Current ESP-Miner
passes that value into its ASIC jobs, but other firmware may roll time or reject
old timestamps. See [BIP310](https://bips.dev/310/) for version-rolling message
semantics.

## Nonce coverage and compatibility limits

Stratum V1 does not contain a standard way for a pool to specify the starting
header nonce. artifactPool can arrange the winning coinbase state, but the miner
controller and ASIC decide how the 32-bit nonce space is partitioned.

The tested Bitaxe starts each job at zero, but the ASIC's internal nonce format
and register configuration constrain which submitted nonce values appear. Other
unmodified miners may:

- Partition or transform nonce space in undocumented ways.
- Preserve or randomize extranonce2 across jobs.
- Require version rolling for efficient operation.
- Roll `ntime` before covering the desired nonce.
- Reject historical timestamps or unusual extranonce sizes.
- Impose minimum coinbase fragment or extranonce lengths.

The project should therefore promise protocol compatibility broadly, while
maintaining a tested device and firmware compatibility matrix. Exact replay
cannot be guaranteed for every closed-source miner solely through Stratum V1.

For an unknown miner, artifactPool can first observe ordinary low-difficulty
submissions to learn the device's extranonce2, time, version, and nonce behavior.

## Share difficulty

Current Bitaxe configurations use an ASIC ticket difficulty of 256. Advertising
a lower Stratum difficulty does not force the ASIC to return hashes below its
hardware filter.

The initial Bitaxe profile should therefore send:

```json
{
  "id": null,
  "method": "mining.set_difficulty",
  "params": [256]
}
```

Any modern historical block winner is far stronger than difficulty 256 and
will be returned and submitted. Difficulty 256 also provides ordinary shares
often enough to confirm that a Bitaxe is connected and hashing.

Very early blocks should initially be excluded. A winning hash from a block
whose network difficulty was below the ASIC ticket threshold might never be
reported by the chip. Before serving any artifact, the importer should verify
that the known block hash satisfies the selected miner profile's share
difficulty.

For larger miners, artifactPool should use a higher per-connection difficulty to
avoid excessive share traffic, while keeping it no higher than the known
historical block hash's actual share difficulty.

## Artifact data model

Each imported block artifact should contain at least:

```text
block_hash
height
version
previous_block_hash
merkle_root
ntime
nbits
winning_nonce
stripped_coinbase
coinbase_txid
coinbase_merkle_branch[]
network_target
block_hash_difficulty
```

The importer should derive a replay split rather than storing assumptions about
the original pool:

```text
coinbase1
extranonce1
winning_extranonce2
extranonce2_size
coinbase2
```

It should also record how the split was chosen and which miner profiles can use
it.

### SegWit blocks

The header Merkle tree is built from transaction IDs, not witness transaction
IDs. For a SegWit block, artifactPool must hash the coinbase's stripped,
non-witness transaction serialization when reconstructing its TXID. The witness
commitment remains present in the coinbase outputs, but the coinbase witness
stack itself is not part of the TXID.

Parsing the serialized raw block is the safest import path because it allows the
importer to handle witness serialization explicitly. `getblock` verbosity 0
provides this data without requiring a transaction index, as long as the block
is available on the node and has not been pruned.

## Stratum session flow

A typical Bitaxe session should look like this:

```text
Miner                                      artifactPool
  |                                             |
  | mining.configure(version-rolling)           |
  |-------------------------------------------->|
  |       success, version mask 00000000        |
  |<--------------------------------------------|
  | mining.subscribe                            |
  |-------------------------------------------->|
  |       subscriptions, extranonce1, size=1    |
  |<--------------------------------------------|
  | mining.authorize                            |
  |-------------------------------------------->|
  |       true                                  |
  |<--------------------------------------------|
  |       mining.set_difficulty(256)            |
  |<--------------------------------------------|
  |       mining.notify(historical artifact)    |
  |<--------------------------------------------|
  |                                             |
  | mining.submit(worker, job, en2, time,       |
  |               nonce, version_bits)          |
  |-------------------------------------------->|
  |       accepted or rejected                  |
  |<--------------------------------------------|
```

The server should also tolerate or implement common methods such as:

- `mining.extranonce.subscribe`
- `mining.suggest_difficulty`
- `mining.ping`
- `client.get_version`

## Submission validation

Every `mining.submit` must be validated independently. Given the connection's
assigned extranonce1 and the submitted extranonce2, `ntime`, nonce, and version
bits, the server should:

1. Confirm that the job exists and is still valid.
2. Check extranonce2 length and encoding.
3. Enforce the negotiated version mask.
4. Reconstruct the stripped coinbase transaction.
5. Calculate its TXID.
6. Fold the TXID through the stored Merkle branch.
7. Serialize the 80-byte header with correct byte order.
8. Double-SHA256 the header.
9. Check the connection's share target.
10. Check the historical block's target encoded by `nbits`.
11. Declare the artifact rediscovered only if the resulting header hash exactly
    equals the stored historical block hash.

Normal shares prove that the miner is working but are not artifact discoveries.
A submitted hash could satisfy the easy pool target while using a different
extranonce2, version, time, or Merkle root.

artifactPool must never forward a historical result to Bitcoin Core or the P2P
network.

## Proposed architecture

### 1. Artifact importer

- Connect to Bitcoin Core or read a raw block fixture.
- Parse the block and all transaction boundaries.
- Produce the stripped coinbase serialization.
- Build the coinbase-to-root Merkle branch from transaction IDs.
- Verify the branch against the header's Merkle root.
- Recreate the complete header and verify its hash and proof of work.
- Select a compatible synthetic extranonce split.
- Reject artifacts incompatible with the configured ASIC ticket threshold.
- Save a portable, versioned artifact file.

### 2. Stratum V1 TCP server

- Implement newline-delimited JSON-RPC over TCP.
- Track request IDs and per-connection state.
- Support configure, subscribe, authorize, and submit.
- Assign the artifact's fixed extranonce1.
- Send miner-profile-specific share difficulty.
- Send one clean historical job and keep it valid long enough for ASIC coverage.
- Avoid unnecessary notify messages that restart a miner's search.

### 3. Job builder

- Convert stored header fields into Stratum V1 byte order.
- Emit the synthetic `coinbase1` and `coinbase2`.
- Emit the historical coinbase Merkle branch in internal byte order.
- Disable version rolling for strict replay jobs.
- Give each issued job a stable, unique job ID.

### 4. Share and artifact validator

- Reconstruct every submitted candidate deterministically.
- Distinguish malformed, stale, duplicate, low-difficulty, valid-share, and
  artifact-found results.
- Record the complete reconstructed header for debugging.
- Deduplicate repeated rediscoveries of the same artifact.

### 5. Observability and compatibility profiles

- Log miner user agent, firmware-reported identity, and connection settings.
- Record extranonce2, nonce, ntime, version bits, computed hash, and difficulty.
- Track accepted, rejected, duplicate, and artifact-winning submissions.
- Provide explicit profiles for Bitaxe and other verified miners.
- Report why a session cannot reach the historical header when observed fields
  diverge from it.

## Implementation plan

### Phase 1: deterministic artifact library

- Define the artifact file format.
- Implement block parsing and witness stripping.
- Implement TXID, Merkle branch, compact target, header, and difficulty helpers.
- Import one modern block fixture.
- Verify that the known nonce reproduces the expected historical hash.
- Generate and verify the one-byte synthetic extranonce split.

Phase 1 is complete only when a test can reconstruct the exact historical
header entirely from the generated Stratum fields.

### Phase 2: minimal Stratum server

- Implement the TCP JSON-RPC session.
- Support a single configured artifact and multiple clients.
- Implement configurable BIP310 version-mask handling.
- Send difficulty 256 and a clean historical job.
- Validate normal and winning submissions.
- Add deterministic protocol transcript tests.

### Phase 3: Bitaxe hardware integration

- Connect a stock Bitaxe running a recorded ESP-Miner version.
- Confirm that ordinary difficulty-256 shares arrive.
- Confirm submitted extranonce2 begins at `00`.
- Confirm submitted `ntime` and version bits remain exact.
- Confirm the historical winning nonce is submitted and recognized.
- Repeat the same artifact enough times to detect intermittent nonce coverage
  or job-expiration behavior.

### Phase 4: artifact catalog and miner profiles

- Import blocks by height or hash from Bitcoin Core.
- Add artifact rotation and replay policies.
- Add per-device difficulty and compatibility settings.
- Test additional stock miners without firmware modification.
- Publish a compatibility matrix with exact model and firmware versions.

### Phase 5: operator interface

- Show connected miners and active artifacts.
- Display share and reconstructed-header details.
- Highlight an artifact rediscovery event.
- Export reproducible session transcripts for debugging and demonstrations.

## Initial acceptance criteria

The first usable release should demonstrate all of the following:

- A raw historical block can be converted into a self-contained artifact.
- The importer independently verifies its Merkle root, header hash, and PoW.
- A stock Bitaxe connects using its normal Stratum V1 pool configuration.
- Version rolling is controlled without modifying the miner.
- The first intended extranonce2 reconstructs the historical coinbase.
- artifactPool receives and validates ordinary shares.
- The Bitaxe submits the known historical winning nonce.
- artifactPool reconstructs the exact historical block hash and reports the
  artifact as rediscovered.
- Nothing is submitted to Bitcoin Core or broadcast to the Bitcoin network.

## Phase 1 importer usage

The deterministic importer and Stratum server are implemented in Python 3.9+ without runtime
dependencies. Install it in a virtual environment:

```shell
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Run its tests with:

```shell
python -m unittest discover -s tests -v
```

### Import from Bitcoin Core RPC

Bitcoin Core RPC provides the canonical serialized block through `getblock`
verbosity 0. RPC credentials are read from environment variables so they do not
appear in shell history:

```shell
export BITCOIN_RPC_USER='your-rpc-user'
export BITCOIN_RPC_PASSWORD='your-rpc-password'

artifact-import \
  --rpc-url http://bitcoin-node.example:8332 \
  --block 845484 \
  --output artifacts/block-845484.json
```

A local Bitcoin Core cookie can be used instead:

```shell
artifact-import \
  --rpc-url http://127.0.0.1:8332 \
  --rpc-cookie ~/.bitcoin/.cookie \
  --block 845484 \
  --output artifacts/block-845484.json
```

Some node appliances restrict direct Bitcoin RPC by client address. If an RPC
call from another machine receives HTTP 403, run `bitcoin-cli` through SSH on
the node and pipe its raw block hex to the importer:

```shell
NODE_USER='your-node-user'
NODE_HOST='bitcoin-node.example'
ssh "${NODE_USER}@${NODE_HOST}" '<working bitcoin-cli command> getblock <block-hash> 0' \
  | artifact-import --stdin --height 845484 \
      --output artifacts/block-845484.json
```

The exact `bitcoin-cli` or container command depends on the node deployment.
The importer only requires the resulting raw block hex on standard input.

### Import from Electrum

Electrum protocol 1.4 can supply the smaller, sufficient proof set directly:

- `blockchain.block.header` returns the exact 80-byte block header.
- `blockchain.transaction.id_from_pos(height, 0, true)` returns the coinbase
  TXID and its Merkle branch.
- `blockchain.transaction.get` returns the raw coinbase transaction.

Import directly from a plaintext Electrum protocol endpoint:

```shell
artifact-import \
  --electrum-server electrum.example:50001 \
  --block 845484 \
  --output artifacts/block-845484.json
```

For a TLS endpoint, use `--electrum-ssl`; the default TLS port is 50002. The
`--electrum-insecure` option exists for a deliberately self-signed local
endpoint, but authenticated certificates are preferred.

The importer negotiates protocol 1.4, verifies the server reports the Bitcoin
mainnet genesis hash, strips witness from the returned coinbase before computing
its TXID, converts the proof hashes to Bitcoin internal byte order, and verifies
the resulting root against the header. It then independently verifies the
header hash and proof of work.

This path does not download the other transactions in the block. It does not
need them: the coinbase Merkle proof cryptographically commits the coinbase to
the same root. As with a direct RPC import, artifactPool trusts the local server
to return the best-chain header for the requested height.

References:

- [ElectrumX `blockchain.transaction.id_from_pos`](https://electrumx.readthedocs.io/en/latest/protocol-methods.html#blockchain-transaction-id-from-pos)
- [Electrum protocol transaction retrieval](https://electrum.readthedocs.io/en/latest/protocol.html#blockchain-transaction-get)

### Import from a raw block fixture

Raw block hex can be imported without a running node:

```shell
artifact-import \
  --raw-file tests/fixtures/block_845484.hex \
  --height 845484 \
  --output artifacts/block-845484.json
```

The repository includes two independently known fixtures:

- Block 100,000: four legacy transactions and a two-level coinbase Merkle
  branch.
- Block 845,484: a one-transaction SegWit block, witness-bearing coinbase,
  empty Merkle branch, and a replay split whose winning extranonce2 is `00`.

For every input path, the importer refuses to write a verified artifact unless
the transaction Merkle root matches the header and the header hash satisfies
the target encoded by `nbits`.

## Phase 2 Stratum V1 server

The minimal replay server loads and re-verifies an artifact before opening its
TCP listener. Start it with the installed console command:

```shell
artifact-pool \
  --artifact artifacts/block-845484.json \
  --host 0.0.0.0 \
  --port 3333 \
  --difficulty 256
```

It can also be run directly from the source checkout:

```shell
PYTHONPATH=src python3 -m artifactpool.server_cli \
  --artifact artifacts/block-845484.json \
  --host 0.0.0.0 \
  --port 3333 \
  --difficulty 256
```

Strict replay advertises a zero version mask by default. The tested Gamma 601
requires a nonzero contiguous roll mask. This is the verified hardware command:

```shell
PYTHONPATH=src python3 -m artifactpool.server_cli \
  --artifact artifacts/block-845123.json \
  --host 0.0.0.0 \
  --port 3333 \
  --difficulty 256 \
  --version-mask 0000e000 \
  --version-bits-mode bip310
```

In the default `bip310` mode, a nonzero mask clears the masked field in the
`mining.notify` base version and reconstructs it from submitted version bits.
Stock ESP-Miner can also report version bits as an OR/delta from its job's base
version; `bitaxe` mode exists for experiments with that behavior. The verified
Gamma profile uses standard `bip310` reconstruction and the small contiguous
mask above. artifactPool rejects masks outside the BIP320 field.

Configure the Bitaxe's primary pool with the LAN address of the computer running
artifactPool, port `3333`, Stratum V1, TLS disabled, and any non-empty worker
name and password. For current AxeOS APIs, the relevant configuration resembles:

```json
{
  "stratumProtocol": "SV1",
  "stratumURL": "<artifactPool-LAN-IP>",
  "stratumPort": 3333,
  "stratumUser": "bitaxe.artifact-test",
  "stratumPassword": "x",
  "stratumSuggestedDifficulty": 0,
  "stratumExtranonceSubscribe": true,
  "stratumTLS": 0,
  "stratumDecodeCoinbase": true
}
```

The server supports the Phase 2 protocol surface:

- `mining.configure`, including the Bitaxe-compatible successful version mask
  selected at startup (`00000000` by default).
- `mining.subscribe` with the artifact's fixed extranonce1 and extranonce2 size.
- `mining.authorize` for any non-empty worker name.
- `mining.extranonce.subscribe`.
- `mining.suggest_difficulty`.
- `mining.ping`.
- `mining.submit` with either five standard parameters or the sixth BIP310
  version-bits parameter.

After subscription and authorization, the server sends difficulty 256 followed
by one clean historical job. It reconstructs every submitted coinbase, Merkle
root, and 80-byte header; checks the configured share target and historical
target; detects duplicate submissions; and reports an artifact rediscovery only
when the submitted fields reproduce the exact stored historical header.

A successful replay is logged prominently:

```text
ARTIFACT REDISCOVERED height=845123
hash=00000000000000000000b2d10360c7313de304a6c71dc78bfcbc7fb66ea37771
nonce=a57600c8 extranonce2=00
```

## Verified Gamma 601 hardware test

Hardware validation used an unmodified Bitaxe Gamma 601 at stock frequency over
its normal Stratum V1 pool configuration. The device ran an ESP-Miner v2.11
and hashed at about 1.0 TH/s.

The first artifact, block 845,484, verified the handshake, extranonce counter,
version rolling, previous-hash encoding, and normal difficulty-256 shares. Its
known nonce `d69f5225` was not in the nonce pattern observed from this Gamma.
Headers from the local Electrum server were then screened using the empirical
Gamma nonce byte pattern, and block 845,123 was selected with nonce `a57600c8`.

With extranonce2 `00`, version mask `0000e000`, and BIP310 version handling, the
stock miner returned the exact historical nonce in under one second. artifactPool
reconstructed the original header and hash and logged the rediscovery. The
device's own status reported best-session difficulty `402963437565639`, matching
the imported winner to integer precision.

This is an empirical compatibility profile, not a universal BM1370 rule. Future
catalog tooling should learn nonce patterns from ordinary shares and rank
candidate historical blocks per exact model and firmware.

## Catalog setup and serving

`artifact-catalog` scans headers first, then downloads and verifies the
coinbase/Merkle proof only for blocks matching a miner compatibility profile.
The Gamma 601 profile currently requires:

- Winning nonce byte `(nonce >> 8) & 0xff` no greater than `04`.
- Synthetic `extranonce1` equal to `00000000`.
- Winning one-byte `extranonce2` equal to `00`.
- Share difficulty at least 256.

Catalog creation is an explicit, one-time snapshot operation. Choose the first
height to test; unless `--end-height` is supplied, the builder records the
Electrum tip when it starts and scans through that height. Later blocks are not
added automatically.

For example, build a snapshot from height 900,000 through the tip reported by
an Electrum server (replace the example hostname with the server's address):

```shell
PYTHONPATH=src python3 -m artifactpool.catalog_cli \
  --electrum-server electrum.example:50001 \
  --output-dir var/catalog-gamma601 \
  --start-height 900000 \
  --nonce-byte-max 4
```

Use `--end-height HEIGHT` when a reproducible fixed range is preferable to the
current tip. Re-running the setup command rebuilds the catalog; running the pool
never contacts Electrum or modifies the catalog.

Catalog size and build time depend on the selected height range and how many
headers match the compatibility profile.

Run the pool as a normal foreground process with a ten-second timeout. A
rediscovery advances to the next artifact immediately; otherwise the timeout
prevents one incompatible artifact from stopping the experiment. In `loop`
mode, the artifact after the final entry is the first catalog entry. The same
process serves a read-only web dashboard on port 8080:

```shell
PYTHONPATH=src python3 -m artifactpool.server_cli \
  --catalog var/catalog-gamma601/catalog.json \
  --host 0.0.0.0 \
  --port 3333 \
  --difficulty 256 \
  --version-mask 0000e000 \
  --version-bits-mode bip310 \
  --rotation-seconds 10 \
  --catalog-mode loop \
  --stats-db var/artifactpool-stats.sqlite3
```

Open `http://POOL_HOST:8080/` from a browser on the same trusted network. The
dashboard shows the current catalog position and rotation countdown, connected
worker names and peers, each worker's catalog completion, and a filterable
ledger with separate `This loop` and `Previous loops` outcomes. The active loop
uses `Pending`, `Current`, `Not found`, or `Found`; previous loops retain their
last aggregate `Found` or `Not found` result. `Not found` means the job was
served and artifactPool advanced without an exact historical rediscovery.
Persistent previous-loop outcomes require `--stats-db`; without it, only the
current process state is available.

The current-block card parses printable pool tags and messages from the
historical coinbase scriptSig and exposes the full scriptSig hex. It also shows
the block timestamp, network and winning-hash difficulties, compact target,
version, winning nonce, and coinbase Merkle-branch depth.

The artifact ledger automatically centers the active catalog row when the pool
advances. Only the ledger scrolls; the surrounding page stays in place. The
active row remains visible even when a result filter is selected.

The dashboard binds to the Stratum `--host` by default. Use
`--dashboard-host 127.0.0.1`, `--dashboard-port PORT`, or `--no-dashboard` to
change or disable it. It has no authentication and must not be exposed outside
a trusted network.

To make one pass and then exit, change the mode:

```shell
PYTHONPATH=src python3 -m artifactpool.server_cli \
  --catalog var/catalog-gamma601/catalog.json \
  --host 0.0.0.0 \
  --port 3333 \
  --difficulty 256 \
  --version-mask 0000e000 \
  --version-bits-mode bip310 \
  --rotation-seconds 10 \
  --catalog-mode once \
  --stats-db var/artifactpool-stats.sqlite3
```

The rotation timer starts only after the current job has been sent to an
authorized, subscribed miner. Consequently, a disconnected miner does not
consume catalog entries. In `once` mode, the process exits after the final job
has been sent and then either reaches its timeout or is rediscovered.

Each rotation uses a unique Stratum job ID while retaining the subscription's
verified extranonce layout. The SQLite database records jobs served, distinct
artifacts tested, distinct artifacts found, repeated rediscovery submissions,
ordinary shares, and duplicates per worker. Print the current totals with:

```shell
PYTHONPATH=src python3 -m artifactpool.stats_cli \
  --database var/artifactpool-stats.sqlite3
```

The server does not connect to Bitcoin Core, call `submitblock`, or broadcast
anything to the Bitcoin network. The Phase 2 server is intentionally plaintext
and accepts arbitrary worker credentials; expose it only on a trusted local
network.

## Known risks

- Stratum V1 has implementation differences and no single universally enforced
  specification.
- Some miners may not accept the chosen extranonce split or old timestamps.
- A miner may not cover every nonce for the exact coinbase/version/time tuple.
- ASIC ticket filters make some early blocks unsuitable.
- SegWit parsing or hash endianness errors can silently produce the wrong Merkle
  root.
- Firmware changes may alter extranonce counters, version rolling, nonce-space
  allocation, or job timing.

These risks should be handled with deterministic artifact verification,
miner-specific profiles, recorded protocol transcripts, and real hardware tests
rather than assumptions about undocumented ASIC behavior.

## Project status

Phases 1 through 3 are implemented and hardware-verified. The importer parses legacy and SegWit blocks,
builds and verifies the coinbase Merkle branch, validates proof of work, chooses
a deterministic synthetic extranonce split, and writes a versioned artifact.
The included block 845,484 and 845,123 artifacts both reconstruct their
historical coinbases with a winning extranonce2 of `00` and satisfy the
Bitaxe difficulty-256 ticket filter.

The Stratum V1 server performs the Bitaxe handshake, controls version rolling,
serves the generated artifact, reconstructs every submitted header, validates
shares, and detects the exact historical result. Its automated and black-box TCP
tests rediscover block 845,484 from the known submission.

A physical Gamma 601 running stock firmware independently returned block
845,123's historical winning nonce. The next milestone is Phase 4: automate
artifact ranking and add tested profiles for more models and firmware versions.
