"""Direct-mode tests for DomainClaimBounty.

Runs the contract in-process with mocked web and LLM responses
(gltest.direct). Two direct-mode limits shape what is asserted here:

- Value movement is NOT simulated: emit_transfer is a no-op in direct
  mode, so payment is asserted through on-chain state (bounty PAID,
  locked 0, stats total_paid, beneficiary unchanged) rather than
  balances. The Studio checklist in DEPLOY_NOTES.md covers verifying
  the real transfer after deploy.
- Only the leader of a consensus round runs; the validator is captured,
  not executed. Agreement and disagreement are tested explicitly with
  vm.run_validator() after (re)registering the LLM mock, which is how
  the validator's view of the TXT records is simulated. On StudioNet a
  disagreeing validator means the round does not finalize and the
  bounty stays OPEN; in direct mode the leader's settlement is already
  recorded, so the disagreement tests assert run_validator() is False
  rather than re-reading state.

Every test body runs inside `with vm.activate():`. The context
manager's exit evicts the SDK modules, which resets the runner's
one-contract-per-process registration — without it, the second
deploy_contract in the same pytest process fails with
"only one contract is allowed".
"""

import json
import re
from pathlib import Path

from gltest.direct import VMContext, create_address, deploy_contract

from tests.direct.conftest import to_hex

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "contracts" / "DomainClaimBounty.py"
EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples"

ONE_GEN = 10**18

DOMAIN = "example.com"
CLAIM_CODE = "v=spf1 -all"
OTHER_RECORD = "_k2n1y4vw3qtb4skdx9e7dxt97qrmmq9"
GOOGLE_URL = "https://dns.google/resolve?name=example.com&type=TXT"
ALIDNS_URL = "https://dns.alidns.com/resolve?name=example.com&type=TXT"

# Warped time is 2026-11-30T00:00:00Z (unix 1795996800).
NOW = 1795996800
DEADLINE = 1796601600  # 2026-12-07T00:00:00Z, seven days out
AFTER_DEADLINE = "2026-12-08T00:00:00Z"


def _load_fixture(name):
    return (EXAMPLES_DIR / name).read_text()


def _answer(google=None, alidns=None, **extra):
    # The model is only asked to transcribe the two record lists; the
    # claim flags and the loaded-source count are derived by the
    # contract. AliDNS wraps TXT values in quotes, Google does not.
    answer = {
        "google_records": [CLAIM_CODE, OTHER_RECORD] if google is None else google,
        "alidns_records": ['"' + CLAIM_CODE + '"', '"' + OTHER_RECORD + '"'] if alidns is None else alidns,
    }
    answer.update(extra)
    return answer


def _setup():
    """Fresh VM warped to a fixed time."""
    vm = VMContext()
    vm.warp("2026-11-30T00:00:00Z")
    return vm


def _deploy(vm):
    """Deploy the contract and mint test addresses.

    Addresses must be created AFTER deploy: create_address imports
    Address from the genlayer SDK, which only becomes importable once
    deploy_contract has put the SDK on sys.path. Created earlier, it
    silently falls back to raw bytes, which the contract's Address
    storage rejects.
    """
    contract = deploy_contract(CONTRACT_PATH, vm)
    sponsor = create_address("sponsor")
    beneficiary = create_address("beneficiary")
    stranger = create_address("stranger")
    return contract, sponsor, beneficiary, stranger


def _create_bounty(
    contract, vm, sponsor, beneficiary, reward_gen=5, deadline=DEADLINE,
    domain=DOMAIN, claim_code=CLAIM_CODE,
):
    vm.sender = sponsor
    vm.value = reward_gen * ONE_GEN
    result = contract.create_bounty(domain, claim_code, beneficiary, reward_gen, deadline)
    vm.value = 0
    return result["bounty_id"]


def _mock(vm, answer, google_status=200, alidns_status=200, google_body=None, alidns_body=None):
    """Register both resolver answers and one transcription for a round."""
    vm.clear_mocks()
    vm.mock_web(
        re.escape(GOOGLE_URL),
        {"status": google_status, "body": _load_fixture("doh-google-example.json") if google_body is None else google_body},
    )
    vm.mock_web(
        re.escape(ALIDNS_URL),
        {"status": alidns_status, "body": _load_fixture("doh-alidns-example.json") if alidns_body is None else alidns_body},
    )
    vm.mock_llm("transcribing DNS TXT records", json.dumps(answer))


# -- create --------------------------------------------------------------


def test_create_bounty_stores_bounty():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        result = _create_bounty(contract, vm, sponsor, beneficiary)

        assert result == 1

        bounty = contract.get_bounty(1)
        assert bounty["sponsor"] == to_hex(sponsor)
        assert bounty["domain"] == DOMAIN
        assert bounty["claim_code"] == CLAIM_CODE
        assert bounty["beneficiary"] == to_hex(beneficiary)
        assert bounty["reward"] == 5 * ONE_GEN
        assert bounty["locked"] == 5 * ONE_GEN
        assert bounty["status"] == "OPEN"
        assert bounty["deadline"] == DEADLINE
        assert bounty["created_at"] == NOW
        assert bounty["claimed_at"] == 0
        assert bounty["attempts"] == 0
        assert bounty["last_attempt_at"] == 0
        assert bounty["last_google_found"] is False
        assert bounty["last_alidns_found"] is False
        assert bounty["last_google_records"] == []
        assert bounty["last_alidns_records"] == []
        assert bounty["verified_by"] == "0x" + "0" * 40
        assert bounty["sources_loaded"] == 0
        assert bounty["found"] is True


def test_create_bounty_rejects_value_mismatch_and_zero_reward():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        # Attached 4 GEN for a 5 GEN reward.
        vm.sender = sponsor
        vm.value = 4 * ONE_GEN
        with vm.expect_revert("[EXPECTED] attached value must equal the reward exactly"):
            contract.create_bounty(DOMAIN, CLAIM_CODE, beneficiary, 5, DEADLINE)
        vm.value = 0
        assert contract.stats()["bounties"] == 0

        # Zero reward.
        vm.sender = sponsor
        vm.value = 0
        with vm.expect_revert("[EXPECTED] reward must be greater than zero"):
            contract.create_bounty(DOMAIN, CLAIM_CODE, beneficiary, 0, DEADLINE)
        assert contract.stats()["bounties"] == 0


def test_create_bounty_rejects_bad_domain():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        bad_domains = [
            "",
            "example",  # no dot
            "-example.com",  # label starts with a hyphen
            "example-.com",  # label ends with a hyphen
            "example..com",  # empty label
            ".example.com",
            "example.com.",
            "exam ple.com",
            "example_com",
            "example.com/path",
            "a" * 64 + ".com",  # label over 63 characters
            ("a" * 63 + ".") * 4 + "com",  # whole name over 253 characters
        ]
        for bad in bad_domains:
            vm.sender = sponsor
            vm.value = 5 * ONE_GEN
            with vm.expect_revert("[EXPECTED]"):
                contract.create_bounty(bad, CLAIM_CODE, beneficiary, 5, DEADLINE)
            vm.value = 0
        assert contract.stats()["bounties"] == 0


def test_create_bounty_lowercases_domain():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        bounty_id = _create_bounty(contract, vm, sponsor, beneficiary, domain="ExAmPle.COM")

        assert bounty_id == 1
        assert contract.get_bounty(1)["domain"] == "example.com"


def test_create_bounty_rejects_bad_claim_code():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        bad_codes = [
            "",
            "short",  # under 8 characters
            "x" * 129,  # over 128 characters
            'has "quote" inside',
            "has \\backslash inside",
            "tab\tinside the code",
        ]
        for bad in bad_codes:
            vm.sender = sponsor
            vm.value = 5 * ONE_GEN
            with vm.expect_revert("[EXPECTED]"):
                contract.create_bounty(DOMAIN, bad, beneficiary, 5, DEADLINE)
            vm.value = 0
        assert contract.stats()["bounties"] == 0


def test_create_bounty_rejects_zero_beneficiary_and_bad_deadlines():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        from genlayer.py.types import Address

        vm.sender = sponsor
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] beneficiary must not be the zero address"):
            contract.create_bounty(DOMAIN, CLAIM_CODE, Address(bytes(20)), 5, DEADLINE)
        # Deadline too close: under five minutes out.
        with vm.expect_revert("[EXPECTED] deadline must be at least 300 seconds in the future"):
            contract.create_bounty(DOMAIN, CLAIM_CODE, beneficiary, 5, NOW + 299)
        # Deadline in the past.
        with vm.expect_revert("[EXPECTED] deadline must be at least 300 seconds in the future"):
            contract.create_bounty(DOMAIN, CLAIM_CODE, beneficiary, 5, NOW - 1)
        # Deadline over ninety days out.
        with vm.expect_revert("[EXPECTED] deadline must be at most 90 days in the future"):
            contract.create_bounty(DOMAIN, CLAIM_CODE, beneficiary, 5, NOW + 90 * 24 * 60 * 60 + 1)
        vm.value = 0
        assert contract.stats()["bounties"] == 0

        # Both window edges are accepted.
        assert _create_bounty(contract, vm, sponsor, beneficiary, deadline=NOW + 300) == 1
        assert _create_bounty(contract, vm, sponsor, beneficiary, deadline=NOW + 90 * 24 * 60 * 60) == 2


def test_create_bounty_accepts_studio_form_types():
    # Studio's write form delivers numbers as JSON strings and the
    # address as a plain int; both must normalize instead of crashing.
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        vm.sender = sponsor
        vm.value = 5 * ONE_GEN
        result = contract.create_bounty(
            DOMAIN, CLAIM_CODE, int(to_hex(beneficiary), 16), "5", str(DEADLINE)
        )
        vm.value = 0

        assert result["bounty_id"] == 1
        bounty = contract.get_bounty(1)
        assert bounty["beneficiary"] == to_hex(beneficiary)
        assert bounty["reward"] == 5 * ONE_GEN
        assert bounty["deadline"] == DEADLINE


# -- request_attestation: paid path --------------------------------------


def test_attestation_paid_path():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock(vm, _answer())

        # Anyone may trigger; the payout still goes to the beneficiary
        # fixed at creation.
        vm.sender = stranger
        result = contract.request_attestation(1)

        assert result["bounty_id"] == 1
        assert result["status"] == "PAID"
        assert result["claim_found_google"] is True
        assert result["claim_found_alidns"] is True
        assert result["paid"] == 5 * ONE_GEN
        assert result["attempts"] == 1
        # Sorted after normalization; the AliDNS quotes are stripped.
        assert result["google_records"] == [OTHER_RECORD, CLAIM_CODE]
        assert result["alidns_records"] == [OTHER_RECORD, CLAIM_CODE]

        bounty = contract.get_bounty(1)
        assert bounty["status"] == "PAID"
        assert bounty["locked"] == 0
        assert bounty["reward"] == 5 * ONE_GEN
        assert bounty["beneficiary"] == to_hex(beneficiary)
        assert bounty["claimed_at"] == NOW
        assert bounty["attempts"] == 1
        assert bounty["last_attempt_at"] == NOW
        assert bounty["last_google_found"] is True
        assert bounty["last_alidns_found"] is True
        assert bounty["last_google_records"] == [OTHER_RECORD, CLAIM_CODE]
        assert bounty["last_alidns_records"] == [OTHER_RECORD, CLAIM_CODE]
        assert bounty["verified_by"] == to_hex(stranger)
        assert bounty["sources_loaded"] == 2

        stats = contract.stats()
        assert stats["paid"] == 1
        assert stats["total_paid"] == 5 * ONE_GEN


def test_validator_agrees_despite_record_order_and_quoting():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock(vm, _answer())
        contract.request_attestation(1)

        # The validator transcribes the same records in the opposite
        # order, with the quoting swapped between sources. After
        # normalization the lists are identical, so it must agree.
        _mock(
            vm,
            _answer(
                google=[OTHER_RECORD, CLAIM_CODE],
                alidns=[CLAIM_CODE, OTHER_RECORD],
            ),
        )
        assert vm.run_validator() is True


def test_validator_disagrees_on_different_records():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock(vm, _answer())
        contract.request_attestation(1)

        # The validator does not see the claim code on AliDNS.
        _mock(vm, _answer(alidns=['"' + OTHER_RECORD + '"']))
        assert vm.run_validator() is False


# -- request_attestation: not found yet, stays OPEN ----------------------


def test_attestation_not_found_stays_open_then_retry_pays():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary, claim_code="genlayer-claim-not-published-0001")
        _mock(vm, _answer())

        result = contract.request_attestation(1)

        assert result["status"] == "OPEN"
        assert result["claim_found_google"] is False
        assert result["claim_found_alidns"] is False
        assert result["paid"] == 0
        assert result["attempts"] == 1

        bounty = contract.get_bounty(1)
        assert bounty["status"] == "OPEN"
        assert bounty["locked"] == 5 * ONE_GEN
        assert bounty["attempts"] == 1
        assert bounty["last_google_found"] is False
        assert bounty["last_alidns_found"] is False
        assert contract.stats()["open"] == 1
        assert contract.stats()["total_paid"] == 0

        # The owner publishes the code later; a retry settles. The
        # earlier miss never blocked the bounty.
        _mock(
            vm,
            _answer(
                google=[CLAIM_CODE, OTHER_RECORD, "genlayer-claim-not-published-0001"],
                alidns=['"genlayer-claim-not-published-0001"', '"' + OTHER_RECORD + '"'],
            ),
        )
        result = contract.request_attestation(1)

        assert result["status"] == "PAID"
        assert result["paid"] == 5 * ONE_GEN
        assert result["attempts"] == 2
        assert contract.get_bounty(1)["status"] == "PAID"
        assert contract.get_bounty(1)["locked"] == 0


def test_attestation_one_source_found_stays_open():
    # Propagation still in flight: Google shows the code, AliDNS does
    # not yet. The observation is recorded, nothing settles.
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock(vm, _answer(alidns=['"' + OTHER_RECORD + '"']))

        result = contract.request_attestation(1)

        assert result["status"] == "OPEN"
        assert result["claim_found_google"] is True
        assert result["claim_found_alidns"] is False
        assert result["paid"] == 0

        bounty = contract.get_bounty(1)
        assert bounty["status"] == "OPEN"
        assert bounty["locked"] == 5 * ONE_GEN
        assert bounty["last_google_found"] is True
        assert bounty["last_alidns_found"] is False

        # Once the second resolver catches up, the retry pays.
        _mock(vm, _answer())
        assert contract.request_attestation(1)["status"] == "PAID"


def test_attestation_nxdomain_stays_open():
    # Status 3 with no Answer is an answer, not a failure: both lists
    # are empty, the claim is not found, the bounty stays OPEN.
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        nxdomain = _load_fixture("doh-nxdomain.json")
        _mock(vm, _answer(google=[], alidns=[]), google_body=nxdomain, alidns_body=nxdomain)

        result = contract.request_attestation(1)

        assert result["status"] == "OPEN"
        assert result["claim_found_google"] is False
        assert result["claim_found_alidns"] is False
        assert result["google_records"] == []
        assert result["alidns_records"] == []
        bounty = contract.get_bounty(1)
        assert bounty["status"] == "OPEN"
        assert bounty["attempts"] == 1
        assert bounty["locked"] == 5 * ONE_GEN


# -- request_attestation: source failures fail closed --------------------


def test_attestation_source_failures_fail_closed():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        # One resolver down (5xx): transient, nothing settles.
        _mock(vm, _answer(), alidns_status=503)
        with vm.expect_revert("[TRANSIENT]"):
            contract.request_attestation(1)

        # One resolver answering 404: external, nothing settles.
        _mock(vm, _answer(), google_status=404)
        with vm.expect_revert("[EXTERNAL]"):
            contract.request_attestation(1)

        # Empty body: external, nothing settles.
        _mock(vm, _answer(), google_body="")
        with vm.expect_revert("[EXTERNAL]"):
            contract.request_attestation(1)

        # A body that is not a resolver answer (no Status anchor).
        _mock(vm, _answer(), alidns_body='{"hello": "world"}')
        with vm.expect_revert("[EXTERNAL]"):
            contract.request_attestation(1)

        bounty = contract.get_bounty(1)
        assert bounty["status"] == "OPEN"
        assert bounty["attempts"] == 0
        assert bounty["locked"] == 5 * ONE_GEN


def test_attestation_too_many_records_fails_closed():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        # 33 distinct records on one source: over the cap, so the round
        # refuses to settle on a list that may be truncated — even
        # though the claim code is in it.
        many = [CLAIM_CODE] + ["record-%02d" % i for i in range(32)]
        _mock(vm, _answer(google=many))
        with vm.expect_revert("[EXTERNAL]"):
            contract.request_attestation(1)

        bounty = contract.get_bounty(1)
        assert bounty["status"] == "OPEN"
        assert bounty["attempts"] == 0
        assert bounty["locked"] == 5 * ONE_GEN


def test_model_reported_derived_values_must_match_lists():
    # The claim flags and source count are derived by the contract. A
    # model volunteering derived values that contradict its own
    # transcription is rejected, not trusted.
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        _mock(vm, _answer(claim_found_google=False))
        with vm.expect_revert("[LLM_ERROR]"):
            contract.request_attestation(1)

        _mock(vm, _answer(claim_found_alidns=False))
        with vm.expect_revert("[LLM_ERROR]"):
            contract.request_attestation(1)

        _mock(vm, _answer(sources_loaded=1))
        with vm.expect_revert("[LLM_ERROR]"):
            contract.request_attestation(1)

        # Malformed transcriptions are model errors too.
        _mock(vm, {"google_records": "v=spf1 -all", "alidns_records": []})
        with vm.expect_revert("[LLM_ERROR]"):
            contract.request_attestation(1)

        _mock(vm, {"google_records": [42], "alidns_records": []})
        with vm.expect_revert("[LLM_ERROR]"):
            contract.request_attestation(1)

        bounty = contract.get_bounty(1)
        assert bounty["status"] == "OPEN"
        assert bounty["attempts"] == 0


# -- double attestation and deadline -------------------------------------


def test_double_attestation_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock(vm, _answer())
        contract.request_attestation(1)

        with vm.expect_revert("[EXPECTED] bounty is not open"):
            contract.request_attestation(1)
        with vm.expect_revert("[EXPECTED] bounty does not exist"):
            contract.request_attestation(999)


def test_attestation_after_deadline_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock(vm, _answer())

        vm.warp(AFTER_DEADLINE)
        with vm.expect_revert("[EXPECTED] bounty deadline has passed"):
            contract.request_attestation(1)
        assert contract.get_bounty(1)["status"] == "OPEN"


# -- expire --------------------------------------------------------------


def test_expire_bounty_happy_path():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        vm.warp(AFTER_DEADLINE)
        vm.sender = stranger
        result = contract.expire_bounty(1)

        assert result["status"] == "EXPIRED"
        assert result["refunded"] == 5 * ONE_GEN
        bounty = contract.get_bounty(1)
        assert bounty["status"] == "EXPIRED"
        assert bounty["locked"] == 0
        assert bounty["reward"] == 5 * ONE_GEN


def test_expire_bounty_too_early_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        with vm.expect_revert("[EXPECTED] bounty has not expired yet"):
            contract.expire_bounty(1)
        assert contract.get_bounty(1)["status"] == "OPEN"


def test_expire_paid_or_expired_bounty_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock(vm, _answer())
        contract.request_attestation(1)
        assert contract.get_bounty(1)["status"] == "PAID"

        vm.warp(AFTER_DEADLINE)
        with vm.expect_revert("[EXPECTED] bounty cannot expire"):
            contract.expire_bounty(1)

        contract.expire_bounty(2)
        with vm.expect_revert("[EXPECTED] bounty cannot expire"):
            contract.expire_bounty(2)
        with vm.expect_revert("[EXPECTED] bounty does not exist"):
            contract.expire_bounty(999)


# -- views ---------------------------------------------------------------


def test_views_and_stats():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary, reward_gen=5)
        _create_bounty(contract, vm, sponsor, beneficiary, reward_gen=2, claim_code="genlayer-claim-not-published-0001")
        _create_bounty(contract, vm, sponsor, beneficiary, reward_gen=3)

        # Bounty 1 pays; bounty 2 is attested but not found (stays
        # OPEN); bounty 3 expires after the deadline.
        _mock(vm, _answer())
        contract.request_attestation(1)
        contract.request_attestation(2)
        vm.warp(AFTER_DEADLINE)
        contract.expire_bounty(3)

        bounties = contract.list_bounties()["bounties"]
        assert len(bounties) == 3
        assert [b["bounty_id"] for b in bounties] == [1, 2, 3]
        assert bounties[0]["status"] == "PAID"
        assert bounties[1]["status"] == "OPEN"
        assert bounties[1]["attempts"] == 1
        assert bounties[2]["status"] == "EXPIRED"

        stats = contract.stats()
        assert stats["bounties"] == 3
        assert stats["open"] == 1
        assert stats["paid"] == 1
        assert stats["expired"] == 1
        assert stats["total_paid"] == 5 * ONE_GEN

        with vm.expect_revert("[EXPECTED] bounty does not exist"):
            contract.get_bounty(999)
