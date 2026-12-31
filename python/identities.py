"""Client identities: one config, several hub accounts (#79).

A BBS that runs two copies of one league (a local league) needs a client ID
for each copy, since the hub knows each copy as a separate member. This
module turns a config into the identities it signs in as and the leagues each
one syncs.

    [hub]
    url = "https://hub.example"

    [clients.default]            # or, as before, client_id/client_secret in
    client_id = "sj_nonprod_1"   # [hub] and name in [bbs]
    client_secret = "..."
    bbs_name = "SJ eqx-hl #1"

    [clients.sj1]
    client_id = "sj_local_1"
    client_secret = "..."
    bbs_name = "SJ Local 1"      # left out: the default's name

    [leagues.IB.902]             # no suffix: the default identity
    bbs_index = 2

    [leagues.BRE.901.sj1]        # a sub-table named after a client: that client
    bbs_index = 2

A config with no [clients] table at all is exactly what it always was: the
credentials in [hub], every league under the default identity.

Inside a league table, a sub-table is an identity's copy only if it names a
[clients.<name>]; any other sub-table is refused, so a typo cannot quietly
turn into a league of the default identity. No league setting is a table.
"""

import os
import re
from dataclasses import dataclass
from typing import Dict, List

DEFAULT = "default"
# Names go into metrics keys and log file names: keep them plain.
NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")


@dataclass(frozen=True)
class Identity:
    name: str
    client_id: str
    client_secret: str
    bbs_name: str  # how the hub and the league's nodelist name this BBS


@dataclass(frozen=True)
class League:
    identity: str
    game_type: str
    number: str
    config: dict

    @property
    def key(self) -> str:
        """How metrics, the game runner and the daemon name it: BRE_015 for
        the default identity, as always; BRE_013@sj1 for another."""
        base = f"{self.game_type}_{self.number}"
        return base if self.identity == DEFAULT else f"{base}@{self.identity}"

    @property
    def section(self) -> str:
        """Where it is in the config, for messages: leagues.BRE.013.sj1"""
        base = f"leagues.{self.game_type}.{self.number}"
        return base if self.identity == DEFAULT else f"{base}.{self.identity}"

    @property
    def enabled(self) -> bool:
        return self.config.get("enabled", True)

    def label(self) -> str:
        """For log lines: "BRE League 013" or "BRE League 013 as sj1"."""
        text = f"{self.game_type} League {self.number}"
        return text if self.identity == DEFAULT else f"{text} as {self.identity}"


def client_names(config: dict) -> List[str]:
    """The names in [clients], checked; ValueError on a malformed table."""
    clients = config.get("clients", {})
    if not isinstance(clients, dict):
        raise ValueError("[clients] must be a table of [clients.<name>] tables")
    for name, table in clients.items():
        if not NAME.fullmatch(name):
            raise ValueError(f"[clients.{name}]: a client's name may only have letters, "
                             f"digits, - and _ (at most 32)")
        if not isinstance(table, dict):
            raise ValueError(f"clients.{name} must be a table: [clients.{name}]")
    return list(clients)


def leagues(config: dict) -> List[League]:
    """Every league in the config, enabled or not, with the identity it syncs as.

    ValueError for a sub-table that names no client, or names the default
    (leave the suffix off for that)."""
    names = set(client_names(config))
    result: List[League] = []
    games = config.get("leagues", {})
    if not isinstance(games, dict):
        raise ValueError("[leagues] must hold [leagues.<game>.<number>] tables")
    for game_type, numbers in games.items():
        if not isinstance(numbers, dict):
            raise ValueError(f"leagues.{game_type} must hold [leagues.{game_type}.<number>] tables")
        for number, table in numbers.items():
            if not isinstance(table, dict):
                raise ValueError(f"leagues.{game_type}.{number} must be a table")
            own = {}
            for key, value in table.items():
                if not isinstance(value, dict):
                    own[key] = value
                    continue
                where = f"[leagues.{game_type}.{number}.{key}]"
                if key == DEFAULT:
                    raise ValueError(f"{where}: the default client needs no suffix; "
                                     f"use [leagues.{game_type}.{number}]")
                if key not in names:
                    raise ValueError(f"{where} names no client: there is no [clients.{key}]")
                result.append(League(key, game_type, str(number), value))
            # A table holding only identities' copies has no default copy.
            if own or not table:
                # The table itself when it holds no copies, so a change to it
                # (the daemon's tests, a caller's) is seen through the League.
                result.append(League(DEFAULT, game_type, str(number),
                                     table if len(own) == len(table) else own))
    return result


def identities(config: dict, environ=os.environ) -> Dict[str, Identity]:
    """The identities the config signs in as, by name, default first.

    The default identity comes from [clients.default], or from client_id and
    client_secret in [hub] and name in [bbs] as configs always had them,
    never both. Another client's bbs_name defaults to the default's.
    HUB_CLIENT_ID and HUB_CLIENT_SECRET, when set and not empty, override the
    default's. A missing default is an error only if a league uses it, or if
    there is no other identity."""
    names = client_names(config)
    clients = config.get("clients", {})
    hub = config.get("hub", {})
    found: Dict[str, Identity] = {}

    in_hub = bool(hub.get("client_id") or hub.get("client_secret"))
    if in_hub and DEFAULT in clients:
        raise ValueError("The default client is set twice: in [hub] (client_id, client_secret) "
                         "and in [clients.default]. Keep one.")
    source = clients.get(DEFAULT, hub)
    default_id = environ.get("HUB_CLIENT_ID") or source.get("client_id", "")
    default_secret = environ.get("HUB_CLIENT_SECRET") or source.get("client_secret", "")
    bbs = config.get("bbs", {})
    if not isinstance(bbs, dict):
        raise ValueError("[bbs] must be a table")
    if DEFAULT in clients and "bbs_name" in clients[DEFAULT] and bbs.get("name"):
        raise ValueError("The BBS name is set twice: [bbs] name and [clients.default] bbs_name. "
                         "Keep one.")
    default_name = clients.get(DEFAULT, {}).get("bbs_name") or bbs.get("name", "")
    for where, value in (("bbs.name", bbs.get("name", "")),
                         *((f"clients.{n}.bbs_name", t.get("bbs_name", ""))
                           for n, t in clients.items())):
        if not isinstance(value, str):
            raise ValueError(f"{where} must be text, got {value!r}")

    for name in names:
        if name == DEFAULT:
            continue
        table = clients[name]
        client_id = table.get("client_id", "")
        client_secret = table.get("client_secret", "")
        for field, value in (("client_id", client_id), ("client_secret", client_secret)):
            if not isinstance(value, str) or not value:
                raise ValueError(f"[clients.{name}] needs {field}")
        found[name] = Identity(name, client_id, client_secret,
                               table.get("bbs_name") or default_name)

    uses_default = [lg for lg in leagues(config) if lg.identity == DEFAULT and lg.enabled]
    if default_id or default_secret or uses_default or not found:
        if (not isinstance(default_id, str) or not default_id
                or not isinstance(default_secret, str) or not default_secret):
            where = "[clients.default]" if DEFAULT in clients else "[hub]"
            why = (f"; {', '.join('[' + lg.section + ']' for lg in uses_default)} use it"
                   if uses_default else "")
            raise ValueError(f"Client ID and Secret must be set in config ({where}) "
                             f"or environment{why}")
        found = {DEFAULT: Identity(DEFAULT, default_id, default_secret, default_name), **found}

    seen: Dict[str, str] = {}
    for identity in found.values():
        if identity.client_id in seen:
            raise ValueError(f"Clients {seen[identity.client_id]} and {identity.name} have the "
                             f"same client_id ({identity.client_id}); each needs its own")
        seen[identity.client_id] = identity.name
    return found
