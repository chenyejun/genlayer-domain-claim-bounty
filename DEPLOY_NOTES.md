# Deploy notes — DomainClaimBounty

## Constructor

The constructor takes **no arguments**. Deploy with the constructor
fields empty. The first bounty created will be id 1.

Target network: **StudioNet** (chain id 61999), via
https://studio.genlayer.com/contracts. Deploy and run the checklist
with Studio's built-in test accounts only — never a personal wallet,
never a seed phrase or private key. Before deploying, claim from the
Studio faucet so the sponsor test account holds enough testnet GEN
for the checklist below (10 GEN of bounties plus gas; consensus
rounds cost more than plain writes). Use a second built-in test
account as the beneficiary so the payout landing is easy to verify.

Two things to know before starting:

- `request_attestation` takes **only a bounty id**. The executor
  passes no URL: the contract builds both resolver URLs itself from
  the domain stored in the bounty.
- There is **no cancel method**, deliberately. A posted bounty can
  only pay its beneficiary or expire back to the sponsor after the
  deadline, so a sponsor cannot withdraw a reward after the domain
  owner has published the claim code.

## Example bounties for the checklist

Use small bounties so every step is cheap to verify. Amounts are
integer GEN (1 GEN = 10^18 atto GEN). For every bounty except the
short-deadline one in step 7, set the deadline about seven days out:
current unix time + 604800.

### Published claim code (expect PAID)

`example.com` already publishes TXT records that both resolvers
show. Verified on 2026-12-14 against both endpoints:

- Domain: `example.com`
- Claim code: `v=spf1 -all`
- Google: https://dns.google/resolve?name=example.com&type=TXT —
  `Status` 0, `Answer` data values `v=spf1 -all` and
  `_k2n1y4vw3qtb4skdx9e7dxt97qrmmq9` (bare values).
- AliDNS: https://dns.alidns.com/resolve?name=example.com&type=TXT —
  `Status` 0, the same two records with quoted data values
  (`"v=spf1 -all"`, `"_k2n1y4vw3qtb4skdx9e7dxt97qrmmq9"`).

Open both URLs and confirm the two records are still there before
step 3. If `v=spf1 -all` is gone, pick another record both answers
still show and use it as the claim code instead.

### Claim code not published (expect still OPEN)

Same domain, a claim code nobody has published:
`genlayer-claim-not-published-0001` on `example.com`. Both resolvers
load and list the real records, the code is in neither list, and the
bounty stays OPEN with the observation recorded.

### NXDOMAIN (expect still OPEN)

Domain `no-such-domain-0001.example`, claim code `v=spf1 -all`. Both
resolvers answer `Status` 3 with no `Answer` entries. That is an
answer, not a failure: both record lists are empty, the claim is not
found, and the bounty stays OPEN. Confirm both URLs for this domain
show `Status` 3 before step 5:

- https://dns.google/resolve?name=no-such-domain-0001.example&type=TXT
- https://dns.alidns.com/resolve?name=no-such-domain-0001.example&type=TXT

## Checklist

Run the steps in order, from the sponsor test account unless stated
otherwise. After each step, check the state with the view noted.

### 1. `create_bounty` — happy path (published claim code)

Call with domain `example.com`, claim code `v=spf1 -all`, the
beneficiary test account, reward 5 GEN, deadline about seven days
out, attached value 5 GEN.

- Expected: returns bounty id `1`, `status` `OPEN`, `reward`
  `5000000000000000000`, `locked` `5000000000000000000`.
- Verify with `get_bounty(1)`: `sponsor` is the sponsor account,
  `domain` is `example.com`, `claim_code` is `v=spf1 -all`,
  `beneficiary` is the beneficiary account, `reward` and `locked`
  are `5000000000000000000`, `status` is `OPEN`, `attempts` is `0`,
  `last_google_found` and `last_alidns_found` are `false`,
  `last_google_records` and `last_alidns_records` are empty.
- Verify with `list_bounties()`: one bounty, id `1`.
- Verify with `stats()`: `bounties` is `1`, `open` is `1`, `paid` is
  `0`, `expired` is `0`, `total_paid` is `0`.

### 2. `create_bounty` — rejection cases (optional, costs gas each)

- Attached 4 GEN for a 5 GEN reward: reverts with
  `[EXPECTED] attached value must equal the reward exactly`.
- Reward 0 GEN: reverts with
  `[EXPECTED] reward must be greater than zero`.
- Domain `example` (no dot): reverts with
  `[EXPECTED] domain must contain at least one dot`.
- Domain `-example.com` (label starts with a hyphen): reverts with
  `[EXPECTED] domain labels must not start or end with '-'`.
- Claim code `short` (under 8 characters): reverts with
  `[EXPECTED] claim code must be at least 8 characters`.
- Claim code containing a double quote: reverts with
  `[EXPECTED] claim code must not contain quotes or backslashes`.
- Beneficiary the zero address: reverts with
  `[EXPECTED] beneficiary must not be the zero address`.
- Deadline under 300 seconds out: reverts with
  `[EXPECTED] deadline must be at least 300 seconds in the future`.
- Deadline over 90 days out: reverts with
  `[EXPECTED] deadline must be at most 90 days in the future`.
- Domain `EXAMPLE.COM` is **not** a rejection: it is stored
  lowercased as `example.com`. (Only run this if you want the extra
  bounty; it shifts the ids in the steps below.)

### 3. `request_attestation` — published code pays 5 GEN

Call `request_attestation(1)` from any test account — a third account
is a good check that the caller cannot redirect the payout. This is
the consensus call, so it takes longer than the other writes. No URL
is passed; the contract queries both resolvers for `example.com`
itself.

- Expected: returns `status` `PAID`, `claim_found_google` `true`,
  `claim_found_alidns` `true`, `paid` `5000000000000000000`,
  `attempts` `1`, and both record lists equal to
  `["_k2n1y4vw3qtb4skdx9e7dxt97qrmmq9", "v=spf1 -all"]` (sorted, with
  the AliDNS quoting stripped).
- Verify with `get_bounty(1)`: `status` is `PAID`, `locked` is `0`,
  `reward` is still `5000000000000000000`, `beneficiary` is
  unchanged, `claimed_at` is recent, `attempts` is `1`,
  `last_google_found` and `last_alidns_found` are `true`,
  `sources_loaded` is `2`.
- Verify with `stats()`: `paid` is `1`, `total_paid` is
  `5000000000000000000`.
- Verify the **beneficiary account balance** increased by 5 GEN.
  (Direct-mode tests cannot check this; Studio is where the transfer
  is real.)
- If the attestation comes back `UNDETERMINED` or fails to reach
  consensus: retry once — consensus rounds occasionally fail on the
  network, and a single retry is the expected path, not a code
  problem. If it keeps failing, open the two resolver URLs above and
  confirm both still return `Status` 0 with the claim code in the
  `Answer` list.
- Negative check: a second `request_attestation(1)` reverts with
  `[EXPECTED] bounty is not open` — a bounty settles exactly once.
- Negative check: `expire_bounty(1)` reverts with
  `[EXPECTED] bounty cannot expire`.

### 4. `request_attestation` — unpublished code stays OPEN

Create bounty 2 on `example.com` with claim code
`genlayer-claim-not-published-0001`, reward 2 GEN, deadline about
seven days out. Then call `request_attestation(2)`.

- Expected: returns `status` `OPEN`, `claim_found_google` `false`,
  `claim_found_alidns` `false`, `paid` `0`, `attempts` `1`, and both
  record lists show the domain's real TXT records.
- Verify with `get_bounty(2)`: `status` is `OPEN`, `locked` is still
  `2000000000000000000`, `attempts` is `1`, `last_attempt_at` is
  recent. The miss is recorded, nothing settled, and the bounty can
  be attested again whenever the code gets published.
- Verify with `stats()`: `bounties` is `2`, `open` is `1`, `paid` is
  `1`, `total_paid` is still `5000000000000000000`.

### 5. `request_attestation` — NXDOMAIN stays OPEN

Create bounty 3 on `no-such-domain-0001.example` with claim code
`v=spf1 -all`, reward 2 GEN, deadline about seven days out. Then call
`request_attestation(3)`.

- Expected: returns `status` `OPEN`, both claim flags `false`,
  `paid` `0`, `attempts` `1`, and both record lists empty — `Status`
  3 from both resolvers is an answer with no records, not a failure.
- Verify with `get_bounty(3)`: `status` is `OPEN`, `locked` is
  `2000000000000000000`, `attempts` is `1`.
- Verify with `stats()`: `bounties` is `3`, `open` is `2`, `paid` is
  `1`, `expired` is `0`.

### 6. `expire_bounty` — too early reverts

- Negative check: `expire_bounty(2)` before its deadline reverts
  with `[EXPECTED] bounty has not expired yet`.
- Verify with `get_bounty(2)`: still `OPEN`, `locked` unchanged.

### 7. Short deadline — attestation after it reverts, expiry refunds

Create bounty 4 on `example.com` with claim code `v=spf1 -all`,
reward 1 GEN, and a short deadline: current unix time + 330 (the
minimum lead is 300 seconds, so leave a little slack). Wait until the
deadline has passed, then:

- `request_attestation(4)` reverts with
  `[EXPECTED] bounty deadline has passed; expire it instead` — even
  though the claim code is published, the window has closed.
- Verify with `get_bounty(4)`: still `OPEN`, `attempts` is `0`.
- Call `expire_bounty(4)` from any test account.
- Expected: returns `status` `EXPIRED`, `refunded`
  `1000000000000000000`.
- Verify with `get_bounty(4)`: `status` is `EXPIRED`, `locked` is
  `0`, `reward` is still `1000000000000000000`.
- Verify the **sponsor account balance** increased by 1 GEN.
- Negative check: `expire_bounty(4)` again reverts with
  `[EXPECTED] bounty cannot expire`.
- Negative check: `request_attestation(4)` reverts with
  `[EXPECTED] bounty is not open`.

### 8. Views

- `list_bounties()`: four bounties in creation order — `PAID`,
  `OPEN`, `OPEN`, `EXPIRED` — each with its observation record.
- `stats()`: `bounties` is `4`, `open` is `2`, `paid` is `1`,
  `expired` is `1`, `total_paid` is `5000000000000000000`.
- `get_bounty(999)`: reverts with `[EXPECTED] bounty does not exist`.

## After deploy

- Record the deployed address and the explorer link
  (explorer-studio.genlayer.com) for the submission.
- Keep the sponsor test account funded with a little extra GEN for
  the attestation calls (consensus rounds cost more gas than plain
  writes).
- If an attestation comes back `UNDETERMINED` or keeps failing
  consensus on Studio, check the sources first: open both resolver
  URLs for the bounty's domain and confirm they return JSON with a
  `Status` field by plain GET. Retry once before concluding anything
  about the contract.
