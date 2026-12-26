"""The deploy script of the public service: what the two apps get, and what they must never get."""

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts import deploy_azure as dz
from scripts import deploy_public as dp
from spec_review.api.job_child import MOST_BYTES
from spec_review.config import REPO_ROOT, Settings
from spec_review.public.engine import check_safe
from spec_review.public.export import MOST_PICTURES
from spec_review.public.gateway import GatewaySettings, check_complete
from spec_review.public.limits import Limits
from spec_review.public.reader import MOST_PAGE_BYTES

DOTENV = {
    "PROVIDER_LLM": "azure", "PROVIDER_OCR": "azure", "PROVIDER_SEARCH": "azure",
    "AZURE_OPENAI_ENDPOINT": "https://models.example/", "AZURE_OPENAI_KEY": "model-key",
    "AZURE_OPENAI_CHAT_DEPLOYMENT": "gpt-5-mini", "AZURE_OPENAI_EMBED_DEPLOYMENT": "embed-small",
    "AZURE_OPENAI_JUDGE_DEPLOYMENT": "gpt-5.1", "LLM_PRICE_INPUT_PER_MTOK": "0.25", "LLM_PRICE_OUTPUT_PER_MTOK": "2.00",
    "LLM_JUDGE_PRICE_INPUT_PER_MTOK": "1.25", "LLM_JUDGE_PRICE_OUTPUT_PER_MTOK": "10",
    "AZURE_SEARCH_ENDPOINT": "https://srch-example.search.windows.net", "AZURE_SEARCH_KEY": "search-admin-key",
    "AZURE_DOCINTEL_ENDPOINT": "https://scans.example/", "AZURE_DOCINTEL_KEY": "scan-key",
    "SPEND_CAP_DAILY_USD": "500", "RUNS_DIR": "/Users/someone/runs", "LLM_CACHE_DIR": "/Users/someone/.cache/llm",
}
OWNERS_KEYS = ("model-key", "search-admin-key", "search-read-key", "scan-key", "storage-key", "registry-token")
DOMAIN = "kind-sea-123.canadacentral.azurecontainerapps.io"


class FakeAzure:
    """Stands in for the Azure CLI. It remembers what was made, so a second run finds it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.made: set[str] = set()
        self.puts: dict[str, dict[str, Any]] = {}  # by the last part of the address
        self.folders: list[str] = []
        self.query_keys: list[dict[str, str | None]] = [{"name": None, "key": "the-unnamed-default-key"}]
        self.never_ready = False
        self.quota = 0
        self.builds: list[tuple[str, str]] = []

    def build(self, stage: str, ref: str, token: str) -> None:
        assert token == "registry-token"
        self.builds.append((stage, ref))

    def __call__(self, *args: str, check: bool = True, subscription: bool = True, env: Mapping[str, str] | None = None) -> str | None:
        self.calls.append(args)
        answer = self._answer(args, env or {})
        if answer is None and check:
            raise SystemExit(f"az {' '.join(args[:3])} failed")
        return answer

    def _answer(self, args: tuple[str, ...], env: Mapping[str, str]) -> str | None:
        name = args[args.index("-n") + 1] if "-n" in args else ""
        match args[:3]:
            case ("storage", "account", "show") | ("containerapp", "env", "show"):
                if name not in self.made:
                    return None
                return DOMAIN if "properties.defaultDomain" in args else f"/subscriptions/sub/{name}"
            case ("storage", "share-rm", "show"):
                return str(self.quota)
            case ("storage", "share-rm", "create") | ("storage", "share-rm", "update"):
                self.made.add(name)
                self.quota = int(args[args.index("--quota") + 1])
                return ""
            case ("storage", "account", "create") | ("containerapp", "env", "create"):
                self.made.add(name)
                return ""
            case ("storage", "share-rm", "exists"):
                return str(name in self.made).lower()
            case ("storage", "account", "keys"):
                return "storage-key"
            case ("storage", "directory", "create"):
                assert env == {"AZURE_STORAGE_KEY": "storage-key"}
                self.folders.append(name)
                return ""
            case ("search", "query-key", "list"):
                return json.dumps(self.query_keys)
            case ("search", "query-key", "create"):
                self.query_keys.append({"name": name, "key": "search-read-key"})
                return "search-read-key"
            case ("containerapp", "list", *_):
                return json.dumps([n for n in self.puts if n.startswith("ca-")])
            case ("containerapp", "secret", "show"):
                secrets = self.puts[name]["properties"]["configuration"]["secrets"]
                return next(s["value"] for s in secrets if s["name"] == args[args.index("--secret-name") + 1])
            case ("rest", "--method", "PUT"):
                url, body = args[args.index("--url") + 1], args[args.index("--body") + 1]
                assert "/subscriptions/sub-1/resourceGroups/" in url and url.endswith(f"?api-version={dz.API_VERSION}")
                self.puts[url.split("?")[0].rsplit("/", 1)[-1]] = json.loads(Path(body.removeprefix("@")).read_text())
                return ""
            case ("rest", "--method", "GET"):
                app = args[args.index("--url") + 1].split("?")[0].rsplit("/", 1)[-1]
                suffix = "old" if self.never_ready else self.puts[app]["properties"]["template"]["revisionSuffix"]
                return json.dumps({"state": "Succeeded", "ready": f"{app}--{suffix}"})
            case ("identity", "show", *_):
                return "/pull-identity"
            case ("acr", "login", *_):
                return json.dumps({"accessToken": "registry-token"})
            case ("acr", "repository", "show"):
                return ""
        raise AssertionError(f"an unexpected call: az {' '.join(args)}")


@pytest.fixture
def azure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeAzure:
    fake = FakeAzure()
    monkeypatch.setattr(dz, "az", fake)
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "sub-1")
    monkeypatch.setattr(dp, "dotenv_values", lambda path: dict(DOTENV))
    monkeypatch.setattr(dz, "git", lambda *args: "" if args[0] == "status" else "abc1234\n")
    monkeypatch.setattr(dp.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(dp, "answers", lambda url: (200, {"status": "ok", "open": True, "pages": 40}) if ".internal." not in url else (404, None))
    monkeypatch.setattr(dp.build_image, "build", fake.build)
    return fake


def container(spec: dict[str, Any]) -> dict[str, Any]:
    [only] = spec["properties"]["template"]["containers"]
    return dict(only)


def settings_of(spec: dict[str, Any]) -> dict[str, str]:
    """The environment the container's code sees, with the secrets filled in as the platform does."""
    secrets = {s["name"]: s["value"] for s in spec["properties"]["configuration"]["secrets"]}
    return {e["name"]: e["value"] if "value" in e else secrets[e["secretRef"]] for e in container(spec)["env"]}


def mounts(spec: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """{path in the container: (the environment's storage, the folder of the share)}"""
    volumes = {v["name"]: v["storageName"] for v in spec["properties"]["template"]["volumes"]}
    return {m["mountPath"]: (volumes[m["volumeName"]], m["subPath"]) for m in container(spec)["volumeMounts"]}


# ---- the engine ----

def test_the_engine_is_internal_and_its_keys_are_secrets(azure: FakeAzure) -> None:
    dp.main([])
    spec = azure.puts[dp.ENGINE]
    config = spec["properties"]["configuration"]
    assert config["ingress"]["external"] is False and config["ingress"]["allowInsecure"] is False
    assert config["activeRevisionsMode"] == "Single"
    plain = [e["value"] for e in container(spec)["env"] if "value" in e]
    assert not set(plain) & {s["value"] for s in config["secrets"]}
    assert {"azure-openai-key", "azure-search-key", "azure-docintel-key", "engine-key"} == {s["name"] for s in config["secrets"]}
    assert "/Users/" not in json.dumps(spec)


def test_the_engine_accepts_what_it_gets_and_keeps_the_owners_caps(azure: FakeAzure) -> None:
    dp.main([])
    env = settings_of(azure.puts[dp.ENGINE])
    assert (env["SPEND_CAP_RUN_USD"], env["SPEND_CAP_DAILY_USD"], env["SPEND_CAP_MONTHLY_USD"]) == ("3", "10", "20")  # not .env's
    assert env["KNOWLEDGE_DIR"] == "/app/data/packs/larkmere" and env["ENGINE_DIR"] == "/engine"
    local = {k.lower(): v for k, v in env.items()} | {"knowledge_dir": REPO_ROOT / "data" / "packs" / "larkmere"}
    settings = Settings(_env_file=None, **local)  # type: ignore[call-arg, arg-type]
    check_safe(settings)
    assert settings.provider_llm == settings.provider_ocr == settings.provider_search == "azure"


def test_the_engine_can_only_read_the_search_index(azure: FakeAzure) -> None:
    """The owner's key could delete the index. A visitor's PDF is opened next to whatever key is here."""
    dp.main([])
    assert settings_of(azure.puts[dp.ENGINE])["AZURE_SEARCH_KEY"] == "search-read-key"
    assert "search-admin-key" not in json.dumps(azure.puts)
    dp.main(["engine"])
    assert [k["name"] for k in azure.query_keys] == [None, dp.QUERY_KEY]  # made once, and by name, so it can be withdrawn


def test_the_engine_works_in_its_own_folder_of_the_share(azure: FakeAzure) -> None:
    dp.main([])
    assert mounts(azure.puts[dp.ENGINE]) == {"/engine": ("reviews", "engine")}
    assert azure.folders == ["engine", "engine/published", "visitors"]
    [volume] = azure.puts[dp.ENGINE]["properties"]["template"]["volumes"]
    assert {"uid=1000", "gid=1000", "nobrl"} <= set(volume["mountOptions"].split(","))
    assert "mfsymlinks" not in volume["mountOptions"]  # no links on the share, so none can lead out of a review


def test_the_engine_sleeps_until_a_visitor_or_the_daily_deletion_wakes_it(azure: FakeAzure) -> None:
    dp.main([])
    scale = azure.puts[dp.ENGINE]["properties"]["template"]["scale"]
    assert (scale["minReplicas"], scale["maxReplicas"], scale["cooldownPeriod"]) == (0, 1, 300)
    rules = {r["name"]: r for r in scale["rules"]}
    assert "http" in rules["visitors"]  # named, because any other rule replaces the platform's own
    assert rules["daily-deletion"]["custom"] == {"type": "cron", "metadata": {
        "timezone": "Etc/UTC", "start": "0 4 * * *", "end": "5 4 * * *", "desiredReplicas": "1"}}
    assert settings_of(azure.puts[dp.ENGINE])["KEEPALIVE_URL"] == f"https://{dp.ENGINE}.internal.{DOMAIN}/health"


# ---- the gateway ----

def test_the_gateway_is_public_and_has_none_of_the_owners_keys(azure: FakeAzure) -> None:
    dp.main([])
    spec = azure.puts[dp.GATEWAY]
    assert spec["properties"]["configuration"]["ingress"]["external"] is True
    assert not [key for key in OWNERS_KEYS if key in json.dumps(spec)]
    env = settings_of(spec)
    assert set(env) == {"GATEWAY_ENGINE_URL", "GATEWAY_ENGINE_KEY", "GATEWAY_VISITOR_KEY", "GATEWAY_SITES"}
    assert env["GATEWAY_ENGINE_KEY"] == settings_of(azure.puts[dp.ENGINE])["ENGINE_KEY"]
    assert env["GATEWAY_ENGINE_KEY"] != env["GATEWAY_VISITOR_KEY"]
    check_complete(GatewaySettings(**{k.removeprefix("GATEWAY_").lower(): v for k, v in env.items()}))  # type: ignore[arg-type]
    assert "secretRef" in next(e for e in container(spec)["env"] if e["name"] == "GATEWAY_ENGINE_KEY")


def test_the_gateway_reads_the_reviews_and_writes_only_its_counts(azure: FakeAzure) -> None:
    dp.main([])
    assert mounts(azure.puts[dp.GATEWAY]) == {"/published": ("reviews-readonly", "engine/published"), "/visitors": ("reviews", "visitors")}
    modes = {name: azure.puts[name]["properties"]["azureFile"]["accessMode"] for name in ("reviews", "reviews-readonly")}
    assert modes == {"reviews": "ReadWrite", "reviews-readonly": "ReadOnly"}


def test_no_code_in_a_container_can_use_the_registry_identity(azure: FakeAzure) -> None:
    """It can pull every image in the registry, and other projects have theirs there."""
    dp.main([])
    for app in (dp.ENGINE, dp.GATEWAY):
        config = azure.puts[app]["properties"]["configuration"]
        assert config["identitySettings"] == [{"identity": "/pull-identity", "lifecycle": "None"}]
        assert config["registries"] == [{"server": f"{dz.ACR}.azurecr.io", "identity": "/pull-identity"}]


# ---- limits ----

def test_a_limit_in_dotenv_reaches_both_apps(azure: FakeAzure, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dp, "dotenv_values", lambda path: DOTENV | {"PUBLIC_PAGES": "20", "PUBLIC_NOTHING": "1", "PUBLIC_FILES": ""})
    dp.main([])
    for app in (dp.ENGINE, dp.GATEWAY):
        given = {k: v for k, v in settings_of(azure.puts[app]).items() if k.startswith("PUBLIC_")}
        assert given == {"PUBLIC_PAGES": "20"}


@pytest.mark.parametrize(("wrong", "why"), [
    ({"PUBLIC_PAGES": "many"}, "PUBLIC_PAGES"), ({"LLM_PRICE_INPUT_PER_MTOK": "0"}, "LLM_PRICE_INPUT_PER_MTOK"),
    ({"AZURE_OPENAI_KEY": ""}, "AZURE_OPENAI_KEY"), ({"AZURE_SEARCH_ENDPOINT": ""}, "AZURE_SEARCH_ENDPOINT")])
def test_settings_the_apps_would_refuse_stop_the_deploy_first(azure: FakeAzure, monkeypatch: pytest.MonkeyPatch, wrong: dict[str, str],
                                                              why: str) -> None:
    monkeypatch.setattr(dp, "dotenv_values", lambda path: DOTENV | wrong)
    with pytest.raises(SystemExit, match=why):
        dp.main([])
    assert azure.calls == [] and azure.builds == []


# ---- the run itself ----

def test_it_makes_everything_once_in_canada_and_deletes_nothing(azure: FakeAzure) -> None:
    dp.main([])
    first = {app: settings_of(azure.puts[app]) for app in (dp.ENGINE, dp.GATEWAY)}
    created = [c for c in azure.calls if "create" in c and c[:2] != ("storage", "directory")]
    assert [c[:3] for c in created] == [("storage", "account", "create"), ("storage", "share-rm", "create"),
                                        ("containerapp", "env", "create"), ("search", "query-key", "create")]
    assert all(c[c.index("-l") + 1] == "canadacentral" for c in created if "-l" in c) and azure.puts[dp.ENGINE]["location"] == "canadacentral"
    azure.calls.clear()
    dp.main([])
    assert not [c for c in azure.calls if "create" in c and c[:2] != ("storage", "directory")]
    assert {app: settings_of(azure.puts[app]) for app in first} == first  # the same keys, so nobody's count starts again
    assert not [c for c in azure.calls if {"delete", "remove", "DELETE", "purge"} & set(c)]


@pytest.mark.parametrize(("was", "becomes"), [(20, 100), (100, 100), (500, 500)])
def test_a_share_that_is_too_small_grows_and_never_shrinks(azure: FakeAzure, was: int, becomes: int) -> None:
    dp.main(["storage"])
    azure.quota = was
    dp.main(["storage"])
    assert azure.quota == becomes


def test_a_week_at_the_limits_fits_on_the_share() -> None:
    """Security review, 2026-12-25: 45 uploads made for it filled the share, and nobody could upload until they expired."""
    limits, mb = Limits(), 1_000_000
    assert 4 / 3 * MOST_PAGE_BYTES < MOST_BYTES  # a scanned page goes to the engine as base64, in one message
    review = MOST_PICTURES + 2 * limits.upload_mb * mb + MOST_BYTES  # pictures, the upload and its marked-up copy, the text
    day = limits.reviews * review + limits.draft_requests * limits.upload_mb * mb
    assert (limits.keep_days + 1) * day < dp.SHARE_GIB * 2**30  # the deletion runs once a day


def test_no_key_is_printed_or_put_on_a_command_line(azure: FakeAzure, capsys: pytest.CaptureFixture[str]) -> None:
    dp.main([])
    own = [settings_of(azure.puts[dp.GATEWAY])[k] for k in ("GATEWAY_ENGINE_KEY", "GATEWAY_VISITOR_KEY")]
    assert all(re.fullmatch(r"[0-9a-f]{64}", key) for key in own)
    seen = capsys.readouterr().out + json.dumps(azure.calls)
    assert not [key for key in (*OWNERS_KEYS, *own) if key in seen]


def test_both_images_come_from_the_commit_and_the_apps_run_them(azure: FakeAzure) -> None:
    dp.main([])
    assert azure.builds == [(kind, f"{dz.ACR}.azurecr.io/spec-review-{kind}:abc1234") for kind in ("engine", "gateway")]
    for app, (_, ref) in zip((dp.ENGINE, dp.GATEWAY), azure.builds, strict=True):
        assert container(azure.puts[app])["image"] == ref
        assert "command" not in container(azure.puts[app])  # the image's own


def test_an_app_that_does_not_come_up_is_reported_with_the_way_to_find_out_why(azure: FakeAzure) -> None:
    azure.never_ready = True
    with pytest.raises(SystemExit, match=f"az containerapp logs show -n {dp.ENGINE}"):
        dp.main([])
    assert dp.GATEWAY not in azure.puts


def test_the_gateway_waits_for_an_engine(azure: FakeAzure) -> None:
    dp.main(["storage", "environment"])
    with pytest.raises(SystemExit, match="engine step"):
        dp.main(["gateway"])


@pytest.mark.parametrize(("outside", "why"), [
    (lambda url: (200, {"status": "ok"}), "reachable from the internet"),
    (lambda url: (503, None) if ".internal." not in url else (404, None), "does not answer")])
def test_it_ends_with_a_look_from_outside(azure: FakeAzure, monkeypatch: pytest.MonkeyPatch, outside: Callable[[str], Any], why: str) -> None:
    monkeypatch.setattr(dp, "answers", outside)
    with pytest.raises(SystemExit, match=why):
        dp.main([])


def test_the_last_lines_say_how_to_connect_the_site_and_how_to_close_the_door(azure: FakeAzure, capsys: pytest.CaptureFixture[str]) -> None:
    dp.main([])
    shown = capsys.readouterr().out
    assert f"scripts/deploy_site.py --api https://{dp.GATEWAY}.{DOMAIN}" in shown
    assert f"az containerapp ingress disable -n {dp.GATEWAY}" in shown


def test_answers_reads_the_status_and_the_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.host == "nowhere.example":
            raise httpx.ConnectError("no such host")
        return httpx.Response(200, json={"a": 1}) if request.url.path == "/ok" else httpx.Response(404, text="<html>")
    monkeypatch.setattr(dp, "CLIENT", {"transport": httpx.MockTransport(reply)})
    assert dp.answers("https://x.example/ok") == (200, {"a": 1})
    assert dp.answers("https://x.example/other") == (404, None) and dp.answers("https://nowhere.example/") == (0, None)


def test_it_asks_for_a_subscription_and_knows_its_steps(azure: FakeAzure, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit, match="Unknown step"):
        dp.main(["everything"])
    monkeypatch.delenv("AZURE_SUBSCRIPTION_ID")
    with pytest.raises(SystemExit, match="AZURE_SUBSCRIPTION_ID"):
        dp.main([])
    assert azure.calls == []


def test_the_page_limit_and_the_run_cap_fit_together() -> None:
    """A package of the most pages must pass the engine's cap on one run."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert Limits().pages * settings.estimated_cost_per_page_usd < float(dp.CAPS["SPEND_CAP_RUN_USD"])
