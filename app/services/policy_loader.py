"""Load one bounded YAML document and reject ambiguous or invalid policies."""

import re
from pathlib import Path
from typing import ClassVar

import yaml
from pydantic import ValidationError

from app.schemas.policies import PolicyConfig

MAX_POLICY_BYTES = 64 * 1024


class PolicyError(ValueError):
    """The supplied policy cannot be safely used."""


class PolicyLoader(yaml.SafeLoader):
    # Do not alter SafeLoader's global resolver table. The policy format uses
    # canonical decimal integers and lowercase true/false only.
    yaml_implicit_resolvers: ClassVar[
        dict[str | None, list[tuple[str, re.Pattern[str]]]]
    ] = {
        key: [
            (tag, pattern)
            for tag, pattern in resolvers
            if tag
            not in {
                "tag:yaml.org,2002:int",
                "tag:yaml.org,2002:bool",
                "tag:yaml.org,2002:timestamp",
            }
        ]
        for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise PolicyError("YAML anchors and aliases are not allowed")
        if getattr(event, "tag", None) is not None:
            raise PolicyError("explicit YAML tags are not allowed")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise PolicyError("expected a YAML mapping")
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise PolicyError("policy keys must be strings")
            if key in mapping:
                raise PolicyError("duplicate policy key")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


PolicyLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int", re.compile(r"^(?:0|[1-9][0-9]{0,18})$"), list("0123456789")
)
PolicyLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf")
)


def parse_policy(document: str) -> PolicyConfig:
    try:
        if len(document.encode("utf-8")) > MAX_POLICY_BYTES:
            raise PolicyError("policy exceeds size limit")
        data = yaml.load(document, Loader=PolicyLoader)
        return PolicyConfig.model_validate(data)
    except PolicyError:
        raise
    except ValidationError as exc:
        raise PolicyError("invalid policy configuration") from exc
    except (yaml.YAMLError, RecursionError, ValueError) as exc:
        raise PolicyError("invalid YAML policy") from exc


def load_policy(path: Path) -> PolicyConfig:
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_POLICY_BYTES + 1)
        if len(raw) > MAX_POLICY_BYTES:
            raise PolicyError("policy exceeds size limit")
        return parse_policy(raw.decode("utf-8"))
    except (OSError, UnicodeError) as exc:
        raise PolicyError("could not read UTF-8 policy") from exc
