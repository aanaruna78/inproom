"""INPROOM-305 (story INPROOM-46): the optional ClamAV scan of uploads, against a fake clamd on a real
socket."""

import socket

import pytest

from app.config import get_settings
from app.content import scan
from tests.fakes.clamd import EICAR, FakeClamd


@pytest.fixture
def clamd(monkeypatch):
    fake = FakeClamd()
    monkeypatch.setenv("INPROOM_CLAMAV_ADDRESS", fake.address)
    get_settings.cache_clear()
    yield fake
    fake.close()


def test_without_a_scanner_nothing_is_scanned_and_says_so():
    assert not scan.configured()
    assert scan.scan(EICAR) == scan.NOT_SCANNED


def test_a_clean_file_is_streamed_in_chunks_and_clean(clamd):
    data = b"x" * (scan.CHUNK * 3 + 17)
    assert scan.configured()
    assert scan.scan(data) == scan.CLEAN
    assert clamd.scanned == [len(data)]


def test_an_infected_file_names_its_signature(clamd):
    with pytest.raises(scan.Infected) as exc:
        scan.scan(b"prefix " + EICAR + b" suffix")
    assert exc.value.signature == "Eicar-Test-Signature"


@pytest.mark.parametrize(("mode", "error"), [("limit", scan.TooLarge), ("garbage", scan.Unavailable)])
def test_clamd_errors_are_not_clean(clamd, mode, error):
    clamd.mode = mode
    with pytest.raises(error):
        scan.scan(b"anything")


def test_a_scanner_that_hangs_up_or_is_slow_is_unavailable(clamd, monkeypatch):
    clamd.mode = "down"
    with pytest.raises(scan.Unavailable):
        scan.scan(b"anything")
    clamd.mode, clamd.delay = "slow", 1.0
    monkeypatch.setattr(get_settings(), "clamav_timeout_seconds", 0.2)
    with pytest.raises(scan.Unavailable, match="did not answer"):
        scan.scan(b"anything")


def test_an_unreachable_or_malformed_address_is_unavailable(monkeypatch):
    with socket.socket() as s:  # a port nobody listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    for address in (f"127.0.0.1:{port}", "no-port", "host:abc"):
        monkeypatch.setenv("INPROOM_CLAMAV_ADDRESS", address)
        get_settings.cache_clear()
        with pytest.raises(scan.Unavailable):
            scan.scan(b"anything")
