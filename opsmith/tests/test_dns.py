"""
Tests for the DNS check a deploy waits on: the zone's own nameservers are asked first, and the
system's resolver only when they do not have the record.

No test reaches the network. dnspython's look-ups are replaced by a fake zone, and the function
under test is imported here before the autouse ``no_real_dns`` fixture in ``conftest.py``
replaces the module's attribute with the fake every other test uses.
"""

from typing import Dict, List, Optional, Sequence, Tuple

import dns.resolver
import pytest

from opsmith.utils import dns_record_is_published

#: The record a deploy asks somebody to create.
RECORD = {"type": "A", "name": "api.example.test", "value": "203.0.113.10"}

#: The addresses of the zone's two nameservers.
NAMESERVERS = ["198.51.100.1", "198.51.100.2"]


class FakeZone:
    """
    The DNS a check can see: what the zone's own nameservers hold, and what the system's
    resolver answers, which may be stale.
    """

    def __init__(self):
        #: What the zone's nameservers answer, by (name, type).
        self.authoritative: Dict[Tuple[str, str], List[str]] = {}
        #: What the system's resolver answers, by (name, type).
        self.recursive: Dict[Tuple[str, str], List[str]] = {}
        #: Whether the zone itself can be found.
        self.zone_found = True
        #: Every look-up, as ("authoritative" or "recursive", name, type), in order.
        self.lookups: List[Tuple[str, str, str]] = []

    def zone_for_name(self, name: str, lifetime: Optional[float] = None) -> str:
        """Stands in for ``dns.resolver.zone_for_name``."""
        if not self.zone_found:
            raise dns.resolver.NoNameservers()
        return "example.test."

    def resolve(self, name, record_type: str, lifetime: Optional[float] = None) -> List[str]:
        """Stands in for ``dns.resolver.resolve``: the zone's NS, their addresses, and the rest."""
        name = str(name)
        if record_type == "NS" and name == "example.test.":
            return ["ns1.example.test.", "ns2.example.test."]
        if record_type == "A" and name == "ns1.example.test.":
            return [NAMESERVERS[0]]
        if record_type == "A" and name == "ns2.example.test.":
            return [NAMESERVERS[1]]
        self.lookups.append(("recursive", name, record_type))
        return self._answer(self.recursive, name, record_type)

    def resolver(self, configure: bool = True) -> "FakeAuthoritativeResolver":
        """Stands in for ``dns.resolver.Resolver``, as built for the zone's own servers."""
        return FakeAuthoritativeResolver(self)

    @staticmethod
    def _answer(held: Dict[Tuple[str, str], List[str]], name: str, record_type: str) -> List[str]:
        answer = held.get((name, record_type))
        if answer is None:
            raise dns.resolver.NXDOMAIN()
        return answer


class FakeAuthoritativeResolver:
    """A resolver pointed at the zone's own nameservers, answering from what they hold."""

    def __init__(self, zone: FakeZone):
        self.zone = zone
        self.nameservers: Sequence[str] = []

    def resolve(self, name: str, record_type: str, lifetime: Optional[float] = None) -> List[str]:
        """Answers from the zone, refusing to be asked anywhere else."""
        assert list(self.nameservers) == NAMESERVERS
        self.zone.lookups.append(("authoritative", name, record_type))
        return self.zone._answer(self.zone.authoritative, name, record_type)


@pytest.fixture
def zone(monkeypatch) -> FakeZone:
    """Replaces dnspython's look-ups with a fake zone for the length of a test."""
    fake = FakeZone()
    monkeypatch.setattr(dns.resolver, "zone_for_name", fake.zone_for_name)
    monkeypatch.setattr(dns.resolver, "resolve", fake.resolve)
    monkeypatch.setattr(dns.resolver, "Resolver", fake.resolver)
    return fake


def test_a_record_the_zone_holds_is_published_whatever_a_resolver_cached(zone: FakeZone):
    """
    The record was just created, so the zone's own servers have it while the system's resolver
    still remembers the name as missing. Asking the zone first is what ends the wait now rather
    than when that memory runs out - and the stale resolver is never asked.
    """
    zone.authoritative[("api.example.test", "A")] = ["203.0.113.10"]

    assert dns_record_is_published(RECORD) is True
    assert zone.lookups == [("authoritative", "api.example.test", "A")]


def test_a_record_the_zone_lacks_is_asked_of_the_resolver_too(zone: FakeZone):
    """
    The zone's servers do not hold it - the name may be an alias into another zone, which only a
    recursive resolver follows - so the system's resolver is asked, and its answer decides.
    """
    zone.recursive[("api.example.test", "A")] = ["203.0.113.10"]

    assert dns_record_is_published(RECORD) is True
    assert zone.lookups == [
        ("authoritative", "api.example.test", "A"),
        ("recursive", "api.example.test", "A"),
    ]


def test_a_zone_that_cannot_be_found_falls_back_to_the_resolver(zone: FakeZone):
    """Not finding the zone's servers is never a failure: the system's resolver is asked."""
    zone.zone_found = False
    zone.recursive[("api.example.test", "A")] = ["203.0.113.10"]

    assert dns_record_is_published(RECORD) is True
    assert zone.lookups == [("recursive", "api.example.test", "A")]


def test_a_record_nobody_holds_is_not_published(zone: FakeZone):
    """Neither the zone nor the resolver has it, so the wait goes on."""
    zone.authoritative[("api.example.test", "A")] = ["192.0.2.99"]

    assert dns_record_is_published(RECORD) is False
