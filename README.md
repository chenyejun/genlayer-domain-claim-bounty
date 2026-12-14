# DomainClaimBounty

A bounty for proving control of a domain, attested on chain.

## What it does

A sponsor locks a reward in GEN for the owner of one domain. The
bounty names the domain, a claim code, the wallet to pay, and a
deadline. The domain owner proves control by publishing the claim
code as a TXT record on the domain; anyone can then request an
attestation, validator consensus reads the domain's TXT records from
two independent DNS-over-HTTPS resolvers, and the reward pays out
when both resolvers show the claim code:

- **PAID** — both resolvers list the claim code among the domain's
  TXT records. The reward goes to the beneficiary fixed at creation.
- **Still OPEN** — anything else: the code is not published yet, only
  one resolver has picked it up, or the domain does not resolve. The
  round records what it observed (attempt count, time, per-source
  found flags and record lists) and the bounty can be attested again
  later. A miss never permanently blocks the claim.
- **EXPIRED** — after the deadline, anyone can expire the bounty and
  the locked reward returns to the sponsor.

## Why consensus

Whether a TXT record is really published on a domain is exactly what
a sponsor and a domain owner disagree about by construction — the
sponsor wants a reason not to pay, the owner wants the reward for a
record that is merely on its way. Neither side's word can settle it.
The leader and each validator independently fetch the same two
resolver answers and transcribe the TXT record lists; the round only
finalizes when both lists match exactly after normalization.
Settlement is then deterministic code: the model transcribes records
and never outputs a payout decision, and no model text is ever
executed or treated as an instruction.

## Safety design

Four choices carry the safety of the scheme:

1. **The contract builds the source URLs.** `request_attestation`
   takes only a bounty id. Both resolver URLs are constructed by the
   contract from the stored domain, so a round can never be pointed
   at a lookalike domain or a caller-controlled page that happens to
   contain the claim code.
2. **The beneficiary is fixed at creation.** Anyone may trigger the
   attestation, but the reward can only ever go to the address stored
   in the bounty. Copying the published TXT record, or racing the
   owner to trigger the payout, gains an impostor nothing.
3. **There is no cancel method, deliberately.** Once a bounty is
   posted, the funds stay locked until the claim succeeds or the
   deadline passes. A sponsor cannot withdraw the reward after the
   owner has published the claim code and before anyone attests it.
4. **A miss only records an observation.** TXT records propagate
   slowly and owners publish late; neither may permanently block a
   claim that becomes true later. The bounty settles exactly once,
   when both resolvers agree the code is there, or it expires.

## State machine

Per bounty:

```
OPEN -> PAID (both resolvers show the claim code)
OPEN -> EXPIRED (anyone, after the deadline; refunds the sponsor)
OPEN -> OPEN (claim code not in both resolvers yet; retry later)
```

A PAID bounty can never expire, and a second `request_attestation`
on it reverts. An EXPIRED bounty cannot be attested or expired again.

## Money rules

- Amounts are integer GEN only (1 GEN = 10^18 atto GEN). No
  fractional GEN anywhere.
- `create_bounty` is payable and the attached value must equal the
  reward exactly, so the contract never holds unaccounted dust.
- The reward pays exactly once, to the stored beneficiary, and only
  from that bounty's own locked funds.
- `expire_bounty` (anyone, after the deadline, while OPEN) refunds
  the full locked reward to the sponsor in one transfer. It is the
  only way funds leave an unclaimed bounty.

## Methods

Writes (3):

- `create_bounty(domain, claim_code, beneficiary, reward_gen, deadline)` — payable; locks the reward.
- `request_attestation(bounty_id)` — consensus round; pays the beneficiary when both resolvers show the claim code, otherwise records the observation and leaves the bounty OPEN.
- `expire_bounty(bounty_id)` — anyone, after the deadline, while OPEN; refunds the sponsor.

Views (3):

- `get_bounty(bounty_id)` — one bounty with its observation record.
- `list_bounties()` — all bounties in creation order.
- `stats()` — `bounties`, `open`, `paid`, `expired`, `total_paid`.

Input rules: the domain is stored lowercased (DNS names are
case-insensitive), must contain at least one dot, and each label is
1–63 characters of letters, digits and hyphens, never starting or
ending with a hyphen. The claim code is 8–128 printable ASCII
characters with no double quote or backslash — both would make the
published record ambiguous across resolvers. The deadline must be at
least 300 seconds and at most 90 days in the future.

## Sources

Both sources are built by the contract from the stored domain; the
caller supplies no URL:

```
https://dns.google/resolve?name={domain}&type=TXT
https://dns.alidns.com/resolve?name={domain}&type=TXT
```

Both are public DNS-over-HTTPS JSON endpoints, no token needed. An
answer carries a `Status` code (0 for an answer, 3 for NXDOMAIN) and,
when records exist, an `Answer` list whose entries hold the TXT value
in `data`. The two resolvers render the same record differently:
Google returns the bare value (`v=spf1 -all`), AliDNS wraps it in
quotes (`"v=spf1 -all"`). Normalization strips surrounding whitespace
and one pair of surrounding quotes, then sorts and deduplicates, so
the two lists compare item for item and record order never breaks
agreement.

Both resolvers must load for a round to settle — there is no one-feed
payout. A network error, 429 or 5xx is transient; any other non-2xx,
an empty body, or a body with no `Status` field fails the round
closed, and the bounty stays OPEN with nothing recorded. A non-zero
DNS status is an answer, not a failure: that source simply has no
records, the claim is not found there, and the observation is
recorded.

Extraction is bounded and anchored: the judge cuts one window around
the `Status` header and one around each `data` entry instead of
reading a page head. Each source may carry at most 32 TXT records;
past that the round fails closed rather than settling on a possibly
truncated transcription, because a dropped record could be the claim
code itself. The same applies when the answer is too large to
transcribe within the excerpt cap — truncation is never silent.

## Agreement

The round finalizes only when the normalized record lists from both
resolvers, the derived claim flags, and the loaded-source count match
exactly between leader and validator. The model is only asked to
transcribe the two record lists. Whether the claim code is in either
list, and how many sources loaded, are derived by the contract from
the normalized lists and its own fetches — the model is never asked
to report them, so a miscount cannot fail a round whose lists agree.
A model that volunteers derived values contradicting its own
transcription is rejected rather than trusted. Before anything is
stored, the complete result is verified as a whole: sorted,
deduplicated, normalized lists within the cap, claim flags that match
those lists, both sources loaded.

## Files

- `contracts/DomainClaimBounty.py` — the contract.
- `tests/direct/test_domain_claim_bounty.py` — 22 direct-mode tests.
- `examples/doh-google-example.json` — a Google resolver answer for `example.com`.
- `examples/doh-alidns-example.json` — the AliDNS answer for the same query, with quoted TXT values.
- `examples/doh-nxdomain.json` — an NXDOMAIN answer (`Status` 3, no `Answer`).
- `DEPLOY_NOTES.md` — the StudioNet deploy checklist.

## Tests

From this directory, with the shared venv:

```
~/workspace/genlayer/fact-check-attestation/.venv/bin/python -m pytest tests/direct/test_domain_claim_bounty.py -q
~/workspace/genlayer/fact-check-attestation/.venv/bin/genvm-lint check contracts/DomainClaimBounty.py
```
