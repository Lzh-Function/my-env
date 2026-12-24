"""Shared host/container routing contract. No model or CLI calls at configuration time."""
import argparse
import hashlib
import json
import re
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
LIMITS = {"max_active_tasks": (3, 1, 16), "max_review_rounds": (5, 1, 20), "max_replans": (3, 0, 8),
          "max_retries": (1, 0, 3), "timeout_seconds": (21600, 0, 86400),
          "lease_timeout_seconds": (120, 1, 1800), "idle_notice_seconds": (1800, 1, 86400)}
ORCHESTRATION = {"enforcement": "balanced", "role_reminder": True, "require_review": True,
                 "allow_parent_small_edits": True}
HOST_FILE = Path(__file__).resolve().parents[2] / "common/skills/delegate/routing.json"


def require(test, message):
    if not test:
        raise ValueError(message)


def keys(obj, allowed, where):
    require(isinstance(obj, dict) and set(obj) <= set(allowed.split()), "Invalid field in " + where)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate JSON key")
    return result


def selection(profile, size, effort=None):
    """Resolve a task-local selection without changing the parent or the stored profile."""
    values = {k: v for k, v in profile.items() if k != "by_size"}
    values.update(profile.get("by_size", {}).get(size, {}))
    if effort is not None:
        require(values["agent"] != "antigravity", "For agy select size or a profile with the desired model ID")
        require(isinstance(effort, str) and re.fullmatch("[a-z]{1,16}", effort), "Invalid effort")
        values["effort"] = effort
    return values


class Policy:
    def __init__(self, path):
        with Path(path).open("rb") as stream:
            raw = stream.read(65537)
        require(len(raw) <= 65536, "routing.json exceeds 64 KiB")
        self.digest = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw, object_pairs_hook=unique)
        keys(data, "version enabled profiles classification rules defaults execution orchestration", "policy")
        require(type(data.get("version")) is int and data["version"] == 1, "Expected version 1")
        self.enabled = data.get("enabled")
        require(type(self.enabled) is bool, "enabled must be boolean")
        options = data.get("orchestration", {})
        keys(options, " ".join(ORCHESTRATION), "orchestration")
        self.orchestration = {**ORCHESTRATION, **options}
        require(self.orchestration["enforcement"] in ("advisory", "balanced", "strict"),
                "Expected advisory, balanced or strict for orchestration.enforcement")
        for option in ORCHESTRATION.keys() - {"enforcement"}:
            require(type(self.orchestration[option]) is bool, "Expected boolean for orchestration." + option)
        self.limits = {}
        execution = data.get("execution", {})
        keys(execution, " ".join(LIMITS) + " gpu web_research", "execution")
        self.web_research = execution.get("web_research", True)
        require(type(self.web_research) is bool, "Expected boolean for execution.web_research")
        self.limits["gpu"] = execution.get("gpu", True)
        require(type(self.limits["gpu"]) is bool, "Expected boolean for execution.gpu")
        for key, (default, low, high) in LIMITS.items():
            value = execution.get(key, default)
            require(type(value) is int and low <= value <= high, "Invalid " + key)
            self.limits[key] = value
        self.classification = data.get("classification")
        self.profiles = data.get("profiles")
        self.rules = data.get("rules")
        require(isinstance(self.classification, dict) and isinstance(self.profiles, dict)
                and isinstance(self.rules, list), "Expected classification, profiles and rules")
        for name, description in self.classification.items():
            require(NAME.fullmatch(name) and isinstance(description, str) and description.strip(),
                    "Invalid classification: " + name)
        for name, profile in self.profiles.items():
            keys(profile, "agent model effort by_size", name)
            require(NAME.fullmatch(name) and profile.get("agent") in ("codex", "claude", "antigravity"),
                    "Invalid profile or agent: " + name)
            variants = profile.get("by_size", {})
            require(isinstance(variants, dict), "Invalid by_size: " + name)
            for size, variant in variants.items():
                require(NAME.fullmatch(size), "Invalid size: " + size)
                keys(variant, "model" if profile["agent"] == "antigravity" else "effort", name)
            for size in (None, *variants):
                chosen = selection(profile, size)
                model, effort = chosen.get("model"), chosen.get("effort")
                require((not self.enabled and model is None) or isinstance(model, str) and MODEL.fullmatch(model),
                        "Set profiles." + name + ".model from the CLI catalog")
                require(effort is None or (isinstance(effort, str) and re.fullmatch("[a-z]{1,16}", effort)
                                            and profile["agent"] != "antigravity"), "Invalid effort: " + name)
        defaults = data.get("defaults", {})
        keys(defaults, "unmatched on_rate_limit", "defaults")
        require(defaults.get("unmatched", "report_to_parent") == "report_to_parent", "Invalid unmatched action")
        self.fallback = defaults.get("on_rate_limit", "report_to_parent")
        names, patterns = set(), []
        for rule in self.rules:
            keys(rule, "id enabled when executor profile access review_capability on_rate_limit default_size", "rule")
            if "default_size" in rule:
                require(isinstance(rule["default_size"], str) and NAME.fullmatch(rule["default_size"]),
                        "Invalid default_size")
            name = rule.get("id")
            require(isinstance(name, str) and NAME.fullmatch(name) and name not in names, "Invalid or duplicate rule id")
            names.add(name)
            when = rule.get("when")
            keys(when, "capability size language", name)
            require(all(isinstance(v, str) and NAME.fullmatch(v) for v in when.values())
                    and when.get("capability") in self.classification, "Invalid conditions: " + name)
            require(type(rule.get("enabled")) is bool, "Expected enabled: " + name)
            if rule["enabled"]:
                require(not any(p.items() <= when.items() for p in patterns), "Unreachable rule: " + name)
                patterns.append(when)
            if "executor" in rule:
                require(rule["executor"] == "parent" and set(rule) <= {"executor","id","enabled","when"},
                        "Invalid parent rule: " + name)
            else:
                require(isinstance(rule.get("profile"), str) and rule["profile"] in self.profiles,
                        "Unknown profile: " + name)
                require(rule.get("access", "write") in ("read", "write"), "Invalid access: " + name)
                fallback = rule.get("on_rate_limit", self.fallback)
                require(isinstance(fallback, str) and (fallback == "report_to_parent" or
                        fallback in self.profiles and fallback != rule["profile"]), "Invalid fallback: " + name)
                if "review_capability" in rule:
                    require(isinstance(rule["review_capability"], str) and rule.get("access", "write") == "write",
                            "Invalid review: " + name)
            if when["capability"] == "literature":
                require(rule.get("access") == "read", "literature needs a read-only public research turn")
            if when["capability"] == "code_review":
                require(rule.get("access") == "read", "code_review needs an independent reader")
            if when["capability"] == "long_running":
                require(rule.get("executor") == "parent", "Long-running jobs belong to the parent")
        for rule in self.rules:
            if rule["enabled"] and "review_capability" in rule:
                audit = self.resolve(rule["review_capability"])
                require(audit.get("access") == "read", "Review must route to an independent reader")

    @property
    def literature_available(self):
        target = "literature" if "literature" in self.classification else "investigation"
        return self.enabled and self.web_research and any(
            rule["enabled"] and rule["when"]["capability"] == target and rule.get("access") == "read"
            for rule in self.rules)

    def resolve(self, capability, size=None, language=None, override=None, reason=None, effort=None):
        if capability == "literature":
            require(self.web_research, "Public research is disabled by execution.web_research")
            if capability not in self.classification:
                # Existing user policies can keep their own investigation profile and overrides.
                prior = self.resolve("investigation", size, language, override, reason, effort)
                require(prior.get("access") == "read", "Define a read-only literature rule")
                return dict(prior, capability=capability)
        attrs = dict(capability=capability, size=size, language=language)
        require(all(v is None or isinstance(v, str) and NAME.fullmatch(v) for v in attrs.values()),
                "Invalid classification attributes")
        for rule in self.rules:
            when = rule["when"]
            if not rule["enabled"] or any(attrs[k] is not None and attrs[k] != v for k, v in when.items()):
                continue
            missing = [k for k in when if attrs[k] is None]
            require(not missing, "Supply " + ", ".join(missing) + " to evaluate " + rule["id"])
            result = dict(rule=rule["id"], policy_digest=self.digest, capability=capability)
            if "executor" in rule:
                # Opting out of the small-edit exception should let the general
                # implementation rule select a delegate. Keep parent-only routes.
                if (capability in ("implementation", "documentation") and when.get("size") == "small"
                        and not self.orchestration["allow_parent_small_edits"]):
                    continue
                require(override is None and effort is None, "Parent-only rule")
                return dict(result, executor="parent")
            profile = rule["profile"]
            if override is not None:
                require(isinstance(override, str) and override in self.profiles and isinstance(reason, str)
                        and reason.strip(), "An explicit override needs a known profile and reason")
                profile = override
            chosen_size = size or rule.get("default_size", "standard")
            return dict(result, executor="delegate", profile=profile, size=chosen_size,
                        **selection(self.profiles[profile], chosen_size, effort),
                        access=rule.get("access", "write"), review_capability=rule.get("review_capability"),
                        on_rate_limit="report_to_parent" if override or effort else rule.get("on_rate_limit", self.fallback))
        raise ValueError("No enabled rule matches this capability and attributes")


def main():
    parser = argparse.ArgumentParser(prog="agentrun routing")
    parser.add_argument("command", choices=("check", "explain"))
    parser.add_argument("--file", type=Path, default=HOST_FILE)
    for key in ("capability", "size", "language", "effort"):
        parser.add_argument("--" + key)
    args = parser.parse_args()
    try:
        policy = Policy(args.file)
        result = {"enabled": policy.enabled, "policy_digest": policy.digest, "models": "unverified",
                  "literature_available": policy.literature_available,
                  "orchestration": policy.orchestration, "limits": policy.limits}
        if args.command == "explain":
            require(args.capability, "Supply --capability")
            result.update(policy.resolve(args.capability, args.size, args.language, effort=args.effort))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
