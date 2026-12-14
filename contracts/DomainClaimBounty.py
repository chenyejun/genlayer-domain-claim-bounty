# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

"""DomainClaimBounty — a bounty for proving control of a domain.

A sponsor locks a reward in GEN for the owner of one domain. The
bounty names the domain, a claim code, the wallet to pay, and a
deadline. The domain owner proves control by publishing the claim
code as a TXT record on the domain; anyone can then request an
attestation, validator consensus reads the domain's TXT records from
two independent DNS-over-HTTPS resolvers, and the reward pays out
when both resolvers show the claim code.

Four design choices carry the safety of the scheme:

1. The contract builds both resolver URLs itself from the stored
   domain. The caller of request_attestation passes no URL at all,
   so a round can never be pointed at a lookalike domain or a
   caller-controlled page that happens to contain the claim code.
2. The beneficiary address is fixed at creation. Anyone may trigger
   the attestation, but the reward can only ever go to that stored
   address, so copying the published TXT record — or racing the
   owner to trigger the payout — gains an impostor nothing.
3. There is deliberately no cancel method. Once a bounty is posted
   the funds stay locked until the claim succeeds or the deadline
   passes, so a sponsor cannot withdraw the reward after the owner
   has published the claim code and before anyone attests it.
4. A round that does not find the claim code in both resolvers only
   records the observation and leaves the bounty OPEN. TXT records
   propagate slowly and owners publish late; neither may permanently
   block a claim that becomes true later. The bounty settles exactly
   once, when both resolvers agree the code is there, or it expires
   after the deadline and refunds the sponsor.

Why consensus: whether a TXT record is really published on a domain
is exactly what a sponsor and a domain owner disagree about by
construction — the sponsor wants a reason not to pay, the owner
wants the reward for a record that is merely on its way. Neither
side's word can settle it. The leader and each validator
independently fetch the same two resolver answers and transcribe the
TXT record lists; the round only finalizes when both lists match
exactly after normalization. Settlement is then deterministic code:
the model transcribes records and never outputs a payout decision.

State machine, per bounty:

    OPEN -> PAID (both resolvers show the claim code)
    OPEN -> EXPIRED (anyone, after the deadline; refunds sponsor)
    OPEN -> OPEN (claim code not in both resolvers yet; retry later)

Money rules: amounts are integer GEN only (1 GEN = 10^18 atto GEN).
create_bounty is payable and the attached value must equal the reward
exactly, so the contract never holds unaccounted dust. The reward
pays exactly once, to the stored beneficiary, and only from that
bounty's own locked funds. expire_bounty refunds the full locked
reward to the sponsor in one transfer.
"""

from dataclasses import dataclass
from datetime import datetime, timezone

from genlayer import *


# Error prefixes. Failures are raised as gl.vm.UserError with one of
# these so the leader and the validators can tell deterministic failures
# apart from transient ones: [EXPECTED] and [EXTERNAL] must match
# exactly, [TRANSIENT] only has to be transient on both sides, and
# [LLM_ERROR] never agrees, so a bad model answer rotates the leader
# instead of locking bad state in.
ERR_EXPECTED = "[EXPECTED]"
ERR_EXTERNAL = "[EXTERNAL]"
ERR_TRANSIENT = "[TRANSIENT]"
ERR_LLM = "[LLM_ERROR]"

ONE_GEN = u256(10**18)
# Largest whole-GEN reward whose atto value still fits in u256.
MAX_REWARD_GEN = u256((2**256 - 1) // 10**18)

# Domain and claim-code bounds. A domain is stored lowercased (DNS
# names are case-insensitive); labels follow the usual 1-63 character
# rule and the whole name at most 253 characters. The claim code is
# published verbatim as a TXT record, so it is printable ASCII with no
# quote or backslash — both would make the published record ambiguous
# across resolvers, which already differ in how they quote TXT data.
MAX_DOMAIN_CHARS = 253
MAX_LABEL_CHARS = 63
MIN_CLAIM_CODE_CHARS = 8
MAX_CLAIM_CODE_CHARS = 128

# Deadline window: at least five minutes out, so the owner has a real
# chance to publish and attest, and at most ninety days, so locked
# funds cannot be parked forever.
MIN_DEADLINE_LEAD_SECONDS = u256(300)
MAX_DEADLINE_LEAD_SECONDS = u256(90 * 24 * 60 * 60)

# Both resolvers must load; there is no one-feed settlement. Each
# source may carry at most 32 TXT records: past that the round fails
# closed instead of settling on a possibly truncated transcription,
# because a dropped record could be the claim code itself.
REQUIRED_SOURCES = 2
MAX_RECORDS_PER_SOURCE = 32
MAX_RECORD_CHARS = 1024

# Bounded extraction (see _extract_relevant): one window per "data"
# entry plus the "Status" header, capped in total. The cap is sized
# so 32 full windows always fit; anything larger fails closed rather
# than being silently cut.
EXTRACT_MAX_WINDOWS = 40
EXTRACT_WINDOW_CHARS = 700
EXTRACT_LEAD_CHARS = 60
MAX_EXCERPT_CHARS = 24000
MAX_PAGE_CHARS = 6000

BOUNTY_OPEN = "OPEN"
BOUNTY_PAID = "PAID"
BOUNTY_EXPIRED = "EXPIRED"


@allow_storage
@dataclass
class Bounty:
    """One domain-claim bounty: who sponsors it, what it pays, and
    what the attestation rounds observed."""

    bounty_id: u256
    sponsor: Address
    # Stored lowercased; the resolver URLs are built from this.
    domain: str
    claim_code: str
    # Fixed at creation; the reward can only ever go here.
    beneficiary: Address
    # Original reward in atto GEN; never changes, so the record stays
    # auditable after settlement.
    reward: u256
    # GEN still locked in this bounty: the reward at creation, 0 after
    # the bounty pays out or refunds.
    locked: u256
    status: str
    # Unix seconds.
    deadline: u256
    created_at: u256
    claimed_at: u256
    # Attestation rounds that reached consensus, and the latest one.
    # A round that does not find the claim code in both resolvers
    # records its observation here and leaves the bounty OPEN.
    attempts: u256
    last_attempt_at: u256
    last_google_found: u256
    last_alidns_found: u256
    # Normalized TXT records from the latest round, joined with "\n".
    last_google_records: str
    last_alidns_records: str
    verified_by: Address
    sources_loaded: u256


def _fail(prefix: str, detail: str) -> None:
    raise gl.vm.UserError(prefix + " " + detail)


def _now_seconds() -> u256:
    """Current transaction time as unix seconds.

    The GenVM wires the standard library clock to the transaction datetime,
    so every validator observes the same value.
    """
    return u256(int(datetime.now(timezone.utc).timestamp()))


def _as_u256(value, label: str) -> u256:
    """Coerce one numeric argument to u256.

    Studio's write form serializes numbers as JSON strings, and the
    pinned py-genlayer's u256() is a pass-through (typing.NewType), so
    it does not convert them: u256("2000000000000000000") is still the
    string, and the first arithmetic on it crashes with
    TypeError: unsupported operand type(s) for +: 'int' and 'str'. int()
    normalizes both forms (a no-op on values that are already ints). A
    string that is not a whole number raises a clean [EXPECTED] revert
    here instead of letting a bare ValueError escape the contract.
    """
    try:
        return u256(int(value))
    except (TypeError, ValueError):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")


def _as_address(value, label: str) -> Address:
    """Coerce one address argument to a real Address object.

    Same class of problem as _as_u256: Studio's write form does not
    send an Address-typed argument through the native calldata address
    encoding, so the hex string typed into the form arrives in the
    method as a plain int, not an Address. The zero-address check does
    not catch that (an int never equals an Address), and the first
    storage write of the value then crashes in AddrDesc.set with
    AttributeError: 'int' object has no attribute 'as_bytes'.

    An int is read as the standard big-endian hex-to-int value (the
    same number Python's int("0x...", 16) and JS BigInt produce), so
    int.to_bytes(20, "big") restores the address bytes. Note the SDK's
    Address.as_int is little-endian and is NOT used here: it is an
    internal quirk, while every wire convention (hex strings, the ABI
    codec, EVM uint160) is big-endian.

    A value that is not an address at all (wrong length, negative int,
    int past 2**160, garbage string) fails here as a clean [EXPECTED]
    revert instead of a bare exception escaping the contract. bool is
    rejected explicitly: it is an int subclass, and True/False must
    never silently become addresses 1 and 0.
    """
    if isinstance(value, Address):
        return value
    if isinstance(value, bool):
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
    if isinstance(value, int):
        if value < 0 or value >= (1 << (Address.SIZE * 8)):
            raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
        return Address(value.to_bytes(Address.SIZE, "big"))
    try:
        return Address(value)
    except Exception:
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")


def _clean_domain(domain: str) -> str:
    """Validate a domain name and return it lowercased.

    Lowercase letters, digits, hyphens and dots only; at least one
    dot; every label 1-63 characters and neither starting nor ending
    with a hyphen; the whole name at most 253 characters. Uppercase
    input is accepted and stored lowercased — DNS names are
    case-insensitive, and the resolver URLs are built from the stored
    form, so the name attested is always the name stored.
    """
    text = str(domain).strip().lower()
    if len(text) == 0:
        _fail(ERR_EXPECTED, "domain must not be empty")
    if len(text) > MAX_DOMAIN_CHARS:
        _fail(ERR_EXPECTED, "domain must be " + str(MAX_DOMAIN_CHARS) + " characters or fewer")
    if "." not in text:
        _fail(ERR_EXPECTED, "domain must contain at least one dot")
    for ch in text:
        if not (("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "-" or ch == "."):
            _fail(ERR_EXPECTED, "domain must use only letters, digits, '-' and '.'")
    for label in text.split("."):
        if len(label) == 0:
            _fail(ERR_EXPECTED, "domain labels must not be empty")
        if len(label) > MAX_LABEL_CHARS:
            _fail(ERR_EXPECTED, "domain labels must be " + str(MAX_LABEL_CHARS) + " characters or fewer")
        if label[0] == "-" or label[len(label) - 1] == "-":
            _fail(ERR_EXPECTED, "domain labels must not start or end with '-'")
    return text


def _clean_claim_code(claim_code: str) -> str:
    """Validate a claim code: 8-128 printable ASCII characters, no
    double quote and no backslash.

    The code is published verbatim as a TXT record and compared
    against the normalized resolver answers. Quotes and backslashes
    are exactly the characters resolvers disagree about when they
    render TXT data (one of the two sources wraps values in quotes),
    so a code containing them could never match reliably.
    """
    text = str(claim_code).strip()
    if len(text) < MIN_CLAIM_CODE_CHARS:
        _fail(ERR_EXPECTED, "claim code must be at least " + str(MIN_CLAIM_CODE_CHARS) + " characters")
    if len(text) > MAX_CLAIM_CODE_CHARS:
        _fail(ERR_EXPECTED, "claim code must be " + str(MAX_CLAIM_CODE_CHARS) + " characters or fewer")
    for ch in text:
        if ch == '"' or ch == "\\":
            _fail(ERR_EXPECTED, "claim code must not contain quotes or backslashes")
        if ord(ch) < 32 or ord(ch) > 126:
            _fail(ERR_EXPECTED, "claim code must be printable ASCII")
    return text


def _google_url(domain: str) -> str:
    """The Google DNS-over-HTTPS JSON endpoint for the domain's TXT
    records. Built by the contract from the stored domain; the caller
    never supplies a URL."""
    return "https://dns.google/resolve?name=" + domain + "&type=TXT"


def _alidns_url(domain: str) -> str:
    """The AliDNS DNS-over-HTTPS JSON endpoint for the domain's TXT
    records, the second independent resolver."""
    return "https://dns.alidns.com/resolve?name=" + domain + "&type=TXT"


def _normalize_record(record: str) -> str:
    """Normalize one transcribed TXT record.

    The two resolvers render the same record differently: Google
    returns the bare value ("v=spf1 -all"), AliDNS wraps it in quotes
    ('"v=spf1 -all"'). Stripping surrounding whitespace and one pair
    of surrounding double quotes makes the two lists comparable item
    for item.
    """
    text = record.strip()
    if len(text) >= 2 and text[0] == '"' and text[len(text) - 1] == '"':
        text = text[1 : len(text) - 1].strip()
    return text


def _normalize_records(raw_records) -> list:
    """Normalize, sort and deduplicate one source's transcribed TXT
    records.

    Sorting makes the agreement check order-insensitive: resolvers do
    not promise a record order, and leader and validator must agree
    even when the two answers list the same records differently.
    More than 32 distinct records fails closed with [EXTERNAL]: the
    round does not settle on a list that may have been truncated in
    transcription, because the dropped record could be the claim.
    """
    if not isinstance(raw_records, list):
        raise gl.vm.UserError("[LLM_ERROR] transcribed records are not a list")
    normalized = []
    for record in raw_records:
        if not isinstance(record, str):
            raise gl.vm.UserError("[LLM_ERROR] transcribed record is not a string")
        if len(record) > MAX_RECORD_CHARS:
            raise gl.vm.UserError("[LLM_ERROR] transcribed record is too long")
        text = _normalize_record(record)
        if text == "":
            raise gl.vm.UserError("[LLM_ERROR] transcribed record is empty")
        if text not in normalized:
            normalized.append(text)
    normalized = sorted(normalized)
    if len(normalized) > MAX_RECORDS_PER_SOURCE:
        _fail(
            ERR_EXTERNAL,
            "a source returned more than " + str(MAX_RECORDS_PER_SOURCE) + " TXT records; not settling",
        )
    return normalized


def _extract_relevant(text: str) -> str:
    """Cut bounded windows out of a resolver answer, around the
    "Status" header and each "data" entry.

    A TXT answer is small, but the extraction is still bounded and
    anchored: the model reads the status code (0 for an answer, 3 for
    NXDOMAIN) and one window per TXT record, never an arbitrary page
    head. The windows are a pure function of the answer text, so
    leader and validator cut identical excerpts.

    Fails closed with [EXTERNAL] when the "Status" anchor is missing
    (the body is not a resolver answer at all), when there are more
    "data" entries than the record cap allows (the round must not
    settle on a truncated record list), or when the windows would
    exceed the excerpt cap. With no "data" entries — NXDOMAIN, or a
    domain with no TXT records — the head of the answer is returned
    so the model can see the status and report an empty list.
    """
    status_pos = text.find('"Status"')
    if status_pos == -1:
        _fail(ERR_EXTERNAL, "DNS source response has no Status field; not settling")
    positions = []
    start = 0
    while True:
        pos = text.find('"data"', start)
        if pos == -1:
            break
        positions.append(pos)
        start = pos + len('"data"')
    if len(positions) > MAX_RECORDS_PER_SOURCE:
        _fail(
            ERR_EXTERNAL,
            "a source returned more than " + str(MAX_RECORDS_PER_SOURCE) + " TXT records; not settling",
        )
    if len(positions) == 0:
        return text[:MAX_PAGE_CHARS]
    windows = []
    total = 0
    anchors = [status_pos] + positions[:EXTRACT_MAX_WINDOWS]
    for pos in anchors:
        begin = pos - EXTRACT_LEAD_CHARS
        if begin < 0:
            begin = 0
        window = text[begin : begin + EXTRACT_WINDOW_CHARS]
        if total + len(window) > MAX_EXCERPT_CHARS:
            _fail(ERR_EXTERNAL, "DNS source response is too large to transcribe; not settling")
        windows.append(window)
        total = total + len(window)
    return "\n---\n".join(windows)


def _error_text(exc) -> str:
    """Read the message out of a UserError / Result, across the runner
    versions that name the payload `.data` or `.message`."""
    for attr in ("data", "message"):
        value = getattr(exc, attr, None)
        if value is not None:
            return str(value)
    return str(exc)


def _leader_error_is_agreeable(leaders_res, judge) -> bool:
    """Decide whether to agree with a leader that failed. Deterministic
    failures (a bad argument, a 4xx) must match exactly. A transient
    failure only has to be transient on both sides. An LLM failure
    always disagrees, so consensus rotates rather than locking bad
    state."""
    leader_msg = _error_text(leaders_res)
    try:
        judge()
    except gl.vm.UserError as exc:
        validator_msg = _error_text(exc)
        if validator_msg.startswith(ERR_EXPECTED) or validator_msg.startswith(ERR_EXTERNAL):
            return validator_msg == leader_msg
        if validator_msg.startswith(ERR_TRANSIENT) and leader_msg.startswith(ERR_TRANSIENT):
            return True
        return False
    except Exception:
        return False
    # The leader failed where this validator succeeded: disagree.
    return False


def _validate_attestation(answer, claim_code: str) -> dict:
    """Check the model's transcription and derive the claim flags.

    The model is only asked to copy the two TXT record lists. Whether
    the claim code is in either list, and how many sources loaded, are
    facts the contract derives itself from the normalized lists and
    its own fetches — the model is never asked to report them, so a
    miscount cannot fail a round whose record lists agree. A model
    that volunteers derived values contradicting the lists it just
    transcribed is rejected as an [LLM_ERROR] rather than trusted:
    its transcription and its conclusion cannot both be right.
    """
    if not isinstance(answer, dict):
        raise gl.vm.UserError("[LLM_ERROR] attestation answer is not a JSON object")
    google_records = _normalize_records(answer.get("google_records"))
    alidns_records = _normalize_records(answer.get("alidns_records"))
    result = {
        "google_records": google_records,
        "alidns_records": alidns_records,
        "claim_found_google": claim_code in google_records,
        "claim_found_alidns": claim_code in alidns_records,
        "sources_loaded": REQUIRED_SOURCES,
    }
    for field in ("claim_found_google", "claim_found_alidns", "sources_loaded"):
        if field in answer and answer.get(field) != result[field]:
            raise gl.vm.UserError("[LLM_ERROR] reported " + field + " does not match the transcribed records")
    if not _verify_attestation_result(result, claim_code):
        raise gl.vm.UserError("[LLM_ERROR] attestation result failed verification")
    return result


def _verify_attestation_result(result: dict, claim_code: str) -> bool:
    """Verify a complete attestation result before anyone trusts it.

    The result a consensus round stores must stand on its own: both
    record lists hold normalized strings, sorted and deduplicated,
    within the per-source cap; the claim flags are exactly what the
    lists imply for this bounty's claim code; and both sources
    loaded. A leader whose derived values do not check out against
    its own lists is not agreed with.
    """
    if not isinstance(result, dict):
        return False
    for field in ("google_records", "alidns_records"):
        records = result.get(field)
        if not isinstance(records, list):
            return False
        if len(records) > MAX_RECORDS_PER_SOURCE:
            return False
        for record in records:
            if not isinstance(record, str) or record == "":
                return False
            if _normalize_record(record) != record:
                return False
        if records != sorted(set(records)):
            return False
    claim_found_google = result.get("claim_found_google")
    claim_found_alidns = result.get("claim_found_alidns")
    if not isinstance(claim_found_google, bool) or not isinstance(claim_found_alidns, bool):
        return False
    if claim_found_google != (claim_code in result["google_records"]):
        return False
    if claim_found_alidns != (claim_code in result["alidns_records"]):
        return False
    loaded = result.get("sources_loaded")
    if not isinstance(loaded, int) or isinstance(loaded, bool):
        return False
    if loaded != REQUIRED_SOURCES:
        return False
    return True


def _fetch_source(url: str) -> str:
    """Fetch one resolver answer, failing closed on any problem.

    Both resolvers must load for a round to settle — there is no
    one-feed payout. A network error, 429 or 5xx is [TRANSIENT]
    (worth retrying); any other non-2xx or an empty body is
    [EXTERNAL]. Either way the bounty stays OPEN and nothing settles.
    """
    try:
        resp = gl.nondet.web.get(url)
    except Exception:
        _fail(ERR_TRANSIENT, "a DNS source could not be loaded; not settling")
    status = resp.status
    if status == 429 or status >= 500:
        _fail(ERR_TRANSIENT, "a DNS source is temporarily unavailable; not settling")
    if status < 200 or status >= 300:
        _fail(ERR_EXTERNAL, "a DNS source returned an error; not settling")
    raw = resp.body
    if raw is None:
        text = ""
    elif isinstance(raw, bytes):
        text = raw.decode("utf-8", "ignore")
    else:
        text = str(raw)
    if len(text) == 0:
        _fail(ERR_EXTERNAL, "a DNS source returned an empty body; not settling")
    return text


# --------------------------------------------------------------------------
# Consensus worker (module level: it takes plain values, touches no
# storage, and is shared by leader and validators, so both sides run
# the same code).
# --------------------------------------------------------------------------
def _judge_attestation(domain: str, claim_code: str) -> dict:
    """Fetch both resolver answers, ask the model to transcribe the
    TXT records, and validate the transcription. Raises a prefixed
    gl.vm.UserError on failure.

    The URLs are built here from the stored domain — the caller of
    request_attestation supplies no URL, so the round always reads
    the bounty's own domain from the same two resolvers. A non-zero
    DNS status (for example 3, NXDOMAIN) is an answer, not a failure:
    that source simply has no records, the claim is not found there,
    and the bounty stays OPEN.
    """
    google_url = _google_url(domain)
    alidns_url = _alidns_url(domain)
    excerpts = [
        {"source": google_url, "excerpt": _extract_relevant(_fetch_source(google_url))},
        {"source": alidns_url, "excerpt": _extract_relevant(_fetch_source(alidns_url))},
    ]
    prompt = (
        "You are transcribing DNS TXT records for one domain from two "
        "resolver answers. Answer with JSON only.\n"
        "\n"
        "Domain: " + domain + "\n"
        "\n"
        "The first excerpt is the Google DNS-over-HTTPS answer for the "
        "domain's TXT records; the second is the AliDNS answer for the "
        "same query. Each excerpt is windows cut around the \"Status\" "
        "header and each \"data\" entry, not necessarily the whole "
        "answer. Copy every \"data\" value from each answer exactly as "
        "shown, including any quote characters that are part of the "
        "value. When an answer's \"Status\" is not 0 (for example 3, "
        "NXDOMAIN) or it has no \"Answer\" entries, that source's list "
        "is empty.\n"
        "\n"
        "Return ONLY a JSON object with exactly these fields:\n"
        '{"google_records": ["v=spf1 -all"], '
        '"alidns_records": ["\\"v=spf1 -all\\""]}.\n'
        "Rules: transcribe only — do not judge whether any record "
        "proves anything, do not add records that are not shown, do "
        "not drop records that are, and do not use outside knowledge."
        "\n\nSources:\n" + str(excerpts)
    )
    try:
        answer = gl.nondet.exec_prompt(prompt, response_format="json")
    except Exception:
        raise gl.vm.UserError("[LLM_ERROR] attestation model call failed")
    return _validate_attestation(answer, claim_code)


def _bounty_to_dict(bounty: Bounty) -> dict:
    return {
        "bounty_id": bounty.bounty_id,
        "sponsor": bounty.sponsor.as_hex,
        "domain": bounty.domain,
        "claim_code": bounty.claim_code,
        "beneficiary": bounty.beneficiary.as_hex,
        "reward": bounty.reward,
        "locked": bounty.locked,
        "status": bounty.status,
        "deadline": bounty.deadline,
        "created_at": bounty.created_at,
        "claimed_at": bounty.claimed_at,
        "attempts": bounty.attempts,
        "last_attempt_at": bounty.last_attempt_at,
        "last_google_found": bounty.last_google_found == u256(1),
        "last_alidns_found": bounty.last_alidns_found == u256(1),
        "last_google_records": bounty.last_google_records.split("\n") if bounty.last_google_records != "" else [],
        "last_alidns_records": bounty.last_alidns_records.split("\n") if bounty.last_alidns_records != "" else [],
        "verified_by": bounty.verified_by.as_hex,
        "sources_loaded": bounty.sources_loaded,
        "found": True,
    }


class DomainClaimBounty(gl.Contract):
    """Domain-ownership bounties with consensus attestation.

    Sponsors lock a reward for the owner of one domain. The owner
    publishes the bounty's claim code as a TXT record; consensus reads
    the domain's TXT records from two independent resolvers and pays
    the fixed beneficiary when both show the code. A round that does
    not find the code in both places only records the observation and
    leaves the bounty OPEN for a later retry. There is no cancel: the
    funds stay locked until the claim succeeds or the deadline passes
    and anyone expires the bounty back to the sponsor.
    """

    bounty_counter: u256
    bounty_ids: DynArray[u256]
    bounties: TreeMap[u256, Bounty]
    total_paid: u256

    def __init__(self):
        self.bounty_counter = u256(0)
        self.total_paid = u256(0)

    def _require_bounty(self, bounty_id: u256) -> Bounty:
        if bounty_id not in self.bounties:
            raise gl.vm.UserError("[EXPECTED] bounty does not exist")
        return self.bounties[bounty_id]

    # -- consensus ------------------------------------------------------
    # One round with gl.vm.run_nondet_unsafe. The leader and each
    # validator re-run _judge_attestation and must agree exactly on
    # the normalized record lists from both resolvers, the derived
    # claim flags, and the loaded-source count. No byte-equality check
    # is used on any model output anywhere in this contract: the
    # comparison is field-by-field on the validated result, and the
    # lists are sorted before comparison, so record order never breaks
    # agreement. The validator also verifies the leader's complete
    # result before agreeing — sorted, deduplicated, normalized lists
    # within the cap, claim flags that match those lists, both sources
    # loaded. The same check runs once more in request_attestation
    # before anything is stored, so the stored record is verified as
    # a whole.
    def _attest_with_consensus(self, domain: str, claim_code: str) -> dict:
        def leader_fn() -> dict:
            return _judge_attestation(domain, claim_code)

        def validator_fn(leaders_res) -> bool:
            if not isinstance(leaders_res, gl.vm.Return):
                return _leader_error_is_agreeable(
                    leaders_res,
                    lambda: _judge_attestation(domain, claim_code),
                )
            try:
                mine = _judge_attestation(domain, claim_code)
            except Exception:
                return False
            leader = leaders_res.calldata
            if not _verify_attestation_result(leader, claim_code):
                return False
            if mine["google_records"] != leader.get("google_records"):
                return False
            if mine["alidns_records"] != leader.get("alidns_records"):
                return False
            if mine["claim_found_google"] != leader.get("claim_found_google"):
                return False
            if mine["claim_found_alidns"] != leader.get("claim_found_alidns"):
                return False
            if mine["sources_loaded"] != leader.get("sources_loaded"):
                return False
            return True

        return gl.vm.run_nondet_unsafe(leader_fn, validator_fn)

    # -- public writes --------------------------------------------------
    @gl.public.write.payable
    def create_bounty(
        self,
        domain: str,
        claim_code: str,
        beneficiary: Address,
        reward_gen: u256,
        deadline: u256,
    ) -> dict:
        """Create a domain-claim bounty and lock its reward in the
        contract.

        The caller is the sponsor. reward_gen is the reward in whole
        GEN (integer GEN only); the attached value must equal it
        exactly, so the contract never holds unaccounted dust. The
        beneficiary is fixed here and can never change: whoever
        triggers the attestation later, the reward can only go to
        this address. The deadline must be at least five minutes and
        at most ninety days in the future. Returns the new bounty id
        with its locked reward in atto GEN.
        """
        # Coerce numeric arguments up front, before any arithmetic,
        # comparison, or storage (see _as_u256): Studio's write form
        # can deliver them as strings.
        reward_gen = _as_u256(reward_gen, "reward")
        deadline = _as_u256(deadline, "deadline")
        # The beneficiary arrives from Studio's form as a plain int,
        # not an Address (see _as_address); normalize before the zero
        # check, or the check silently passes and the Bounty record
        # write crashes.
        beneficiary = _as_address(beneficiary, "beneficiary")
        if beneficiary == Address(bytes(20)):
            raise gl.vm.UserError("[EXPECTED] beneficiary must not be the zero address")
        clean_domain = _clean_domain(domain)
        clean_claim_code = _clean_claim_code(claim_code)
        if reward_gen == u256(0):
            raise gl.vm.UserError("[EXPECTED] reward must be greater than zero")
        if reward_gen > MAX_REWARD_GEN:
            raise gl.vm.UserError("[EXPECTED] reward is too large")
        now = _now_seconds()
        if deadline < now + MIN_DEADLINE_LEAD_SECONDS:
            raise gl.vm.UserError("[EXPECTED] deadline must be at least 300 seconds in the future")
        if deadline > now + MAX_DEADLINE_LEAD_SECONDS:
            raise gl.vm.UserError("[EXPECTED] deadline must be at most 90 days in the future")
        reward = reward_gen * ONE_GEN
        if reward != gl.message.value:
            raise gl.vm.UserError("[EXPECTED] attached value must equal the reward exactly")
        self.bounty_counter = self.bounty_counter + u256(1)
        bounty_id = self.bounty_counter
        self.bounties[bounty_id] = Bounty(
            bounty_id=bounty_id,
            sponsor=gl.message.sender_address,
            domain=clean_domain,
            claim_code=clean_claim_code,
            beneficiary=beneficiary,
            reward=reward,
            locked=reward,
            status=BOUNTY_OPEN,
            deadline=deadline,
            created_at=now,
            claimed_at=u256(0),
            attempts=u256(0),
            last_attempt_at=u256(0),
            last_google_found=u256(0),
            last_alidns_found=u256(0),
            last_google_records="",
            last_alidns_records="",
            verified_by=Address(bytes(20)),
            sources_loaded=u256(0),
        )
        self.bounty_ids.append(bounty_id)
        return {"bounty_id": bounty_id, "status": BOUNTY_OPEN, "reward": reward, "locked": reward}

    @gl.public.write
    def request_attestation(self, bounty_id: u256) -> dict:
        """Run validator consensus on one bounty and settle it if the
        claim code is published.

        Anyone may call this: the caller decides nothing and passes no
        URL — the contract builds both resolver URLs from the stored
        domain, and the reward can only go to the beneficiary fixed at
        creation. The bounty must be OPEN and the deadline must not
        have passed yet; after the deadline the bounty must be expired
        instead. The leader fetches the Google and AliDNS answers and
        transcribes their TXT records; the validator re-runs the same
        judgement and the round only finalizes when both normalized
        record lists and the derived claim flags match exactly. If
        consensus fails, the transaction does not finalize and the
        bounty stays OPEN, so the attestation can be retried.

        After consensus, settlement is deterministic: when both
        resolvers show the claim code the bounty is PAID and the
        locked reward goes to the beneficiary. Otherwise — including
        one resolver showing the code while the other has not caught
        up yet — the round only records the observation (attempt
        count, time, per-source found flags and record lists) and the
        bounty stays OPEN for a later retry. A claim that is not
        published yet never permanently blocks the bounty.
        """
        bounty_id = _as_u256(bounty_id, "bounty id")
        bounty = self._require_bounty(bounty_id)
        if bounty.status != BOUNTY_OPEN:
            raise gl.vm.UserError("[EXPECTED] bounty is not open")
        if _now_seconds() > bounty.deadline:
            raise gl.vm.UserError("[EXPECTED] bounty deadline has passed; expire it instead")
        # Storage cannot be read inside a nondet block: copy first,
        # then hand the consensus round plain in-memory values.
        bounty_mem = gl.storage.copy_to_memory(bounty)
        result = self._attest_with_consensus(bounty_mem.domain, bounty_mem.claim_code)
        # The record that gets stored must verify as a whole, even
        # though consensus already checked it.
        if not _verify_attestation_result(result, bounty_mem.claim_code):
            _fail(ERR_EXPECTED, "consensus result failed attestation verification")
        google_records = result["google_records"]
        alidns_records = result["alidns_records"]
        claim_found_google = bool(result["claim_found_google"])
        claim_found_alidns = bool(result["claim_found_alidns"])
        bounty.attempts = bounty.attempts + u256(1)
        bounty.last_attempt_at = _now_seconds()
        bounty.last_google_found = u256(1) if claim_found_google else u256(0)
        bounty.last_alidns_found = u256(1) if claim_found_alidns else u256(0)
        bounty.last_google_records = "\n".join(google_records)
        bounty.last_alidns_records = "\n".join(alidns_records)
        bounty.verified_by = gl.message.sender_address
        bounty.sources_loaded = u256(int(result["sources_loaded"]))
        if claim_found_google and claim_found_alidns:
            bounty.status = BOUNTY_PAID
            bounty.claimed_at = _now_seconds()
            amount = bounty.locked
            bounty.locked = u256(0)
            self.total_paid = self.total_paid + amount
            self.bounties[bounty_id] = bounty
            gl.get_contract_at(bounty_mem.beneficiary).emit_transfer(value=amount)
            return {
                "bounty_id": bounty_id,
                "status": BOUNTY_PAID,
                "claim_found_google": claim_found_google,
                "claim_found_alidns": claim_found_alidns,
                "google_records": google_records,
                "alidns_records": alidns_records,
                "paid": amount,
                "attempts": bounty.attempts,
            }
        self.bounties[bounty_id] = bounty
        return {
            "bounty_id": bounty_id,
            "status": BOUNTY_OPEN,
            "claim_found_google": claim_found_google,
            "claim_found_alidns": claim_found_alidns,
            "google_records": google_records,
            "alidns_records": alidns_records,
            "paid": u256(0),
            "attempts": bounty.attempts,
        }

    @gl.public.write
    def expire_bounty(self, bounty_id: u256) -> dict:
        """Expire a bounty after its deadline and refund the locked
        reward.

        Anyone may call this, and only once the deadline has passed,
        while the bounty is still OPEN. The locked reward goes back to
        the sponsor in one transfer. A PAID or already EXPIRED bounty
        cannot expire. This is the only way funds leave an unclaimed
        bounty: there is no cancel, by design, so a sponsor cannot
        withdraw a reward after the owner has published the claim code.
        """
        bounty_id = _as_u256(bounty_id, "bounty id")
        bounty = self._require_bounty(bounty_id)
        if bounty.status != BOUNTY_OPEN:
            raise gl.vm.UserError("[EXPECTED] bounty cannot expire")
        if _now_seconds() <= bounty.deadline:
            raise gl.vm.UserError("[EXPECTED] bounty has not expired yet")
        refund = bounty.locked
        bounty.locked = u256(0)
        bounty.status = BOUNTY_EXPIRED
        self.bounties[bounty_id] = bounty
        if refund > u256(0):
            gl.get_contract_at(bounty.sponsor).emit_transfer(value=refund)
        return {"bounty_id": bounty_id, "status": BOUNTY_EXPIRED, "refunded": refund}

    # -- public views ---------------------------------------------------
    @gl.public.view
    def get_bounty(self, bounty_id: u256) -> dict:
        bounty_id = _as_u256(bounty_id, "bounty id")
        return _bounty_to_dict(self._require_bounty(bounty_id))

    @gl.public.view
    def list_bounties(self) -> dict:
        return {"bounties": [_bounty_to_dict(self.bounties[bid]) for bid in self.bounty_ids]}

    @gl.public.view
    def stats(self) -> dict:
        open_bounties = u256(0)
        paid_bounties = u256(0)
        expired_bounties = u256(0)
        for bid in self.bounty_ids:
            status = self.bounties[bid].status
            if status == BOUNTY_OPEN:
                open_bounties = open_bounties + u256(1)
            if status == BOUNTY_PAID:
                paid_bounties = paid_bounties + u256(1)
            if status == BOUNTY_EXPIRED:
                expired_bounties = expired_bounties + u256(1)
        return {
            "bounties": u256(len(self.bounty_ids)),
            "open": open_bounties,
            "paid": paid_bounties,
            "expired": expired_bounties,
            "total_paid": self.total_paid,
        }
