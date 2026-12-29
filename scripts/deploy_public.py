"""Put the public service in Azure: anyone may have a small package reviewed, inside its limits (owner, 2026-12-25).

    AZURE_SUBSCRIPTION_ID=<id> uv run python scripts/deploy_public.py [step ...]

    the site (Netlify) -> the gateway: on the internet, small, no AI keys -> the engine: internal, has the keys

Steps, in order (default: all). Each can be run again: what exists is kept, and nothing is ever deleted.
  storage      a storage account in Canada with one file share, only for what visitors upload and what is made of it
  environment  a Container Apps environment (free while nothing runs), with the share in it twice: to write, and
               read-only
  images       both images for linux/amd64, from the current commit, into the private registry. No Docker is needed
               (scripts/build_image.py)
  engine       internal; its settings come from .env, with the caps below. It sleeps until somebody uploads, and wakes
               once a day to delete what is past its date
  gateway      public; it gets the engine's address and key, and none of the owner's

The resource group, the registry and the identity that pulls images are the ones scripts/deploy_azure.py makes (its
step `base`). To change a limit, put PUBLIC_<NAME> in .env (spec_review/public/limits.py); to change a cap, edit CAPS.
Then run `engine gateway` again, when no review is running: a new engine ends the one it finds.
"""

import argparse
import json
import os
import secrets
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from scripts import build_image  # noqa: E402
from scripts import deploy_azure as dz  # noqa: E402
from spec_review.config import Settings  # noqa: E402
from spec_review.public.engine import check_safe  # noqa: E402
from spec_review.public.gateway import GatewaySettings, check_complete  # noqa: E402
from spec_review.public.limits import Limits  # noqa: E402

LOCATION = "canadacentral"  # next to the Search service, and where Container Apps still takes student subscriptions
ENVIRONMENT = "cae-specreview-public"
STORAGE = os.environ.get("PUBLIC_STORAGE_ACCOUNT", "stspecreviewexamplepub")
SHARE, READ_ONLY = "reviews", "reviews-readonly"  # what the environment calls the share, by what a mount may do
SHARE_GIB = 100  # a ceiling: Azure charges for what is stored, about $0.06 a GiB and month
FOLDERS = ("engine", "engine/published", "visitors")
ENGINE, GATEWAY = "ca-specreview-engine", "ca-specreview-gateway"
SITE = os.environ.get("SITE_URL", "https://spec-review-copilot.netlify.app")
QUERY_KEY = "specreview-public"  # the name of the Search key that can only ask
PACK = "data/packs/larkmere"
CAPS = {"SPEND_CAP_RUN_USD": "3", "SPEND_CAP_DAILY_USD": "3", "SPEND_CAP_MONTHLY_USD": "20"}  # owner, 2026-12-24; $3 a day since 2026-12-29
NEEDED = ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_KEY", "AZURE_OPENAI_CHAT_DEPLOYMENT", "AZURE_OPENAI_EMBED_DEPLOYMENT",
          "AZURE_SEARCH_ENDPOINT", "AZURE_SEARCH_KEY", "AZURE_DOCINTEL_ENDPOINT", "AZURE_DOCINTEL_KEY")
# No mfsymlinks: without it no link can exist on the share, so none can lead out of a review.
MOUNT_OPTIONS = f"uid={dz.APP_UID},gid={dz.APP_UID},dir_mode=0750,file_mode=0640,nobrl"
CLIENT: dict[str, Any] = {}  # for tests
TAG: str | None = None


# ---- what the two apps get ----

def limit_settings(dotenv: Mapping[str, str | None]) -> dict[str, str]:
    """The limits changed in .env. Both apps read them, so both get them."""
    names = [f"PUBLIC_{field.upper()}" for field in Limits.model_fields]
    return {name: value for name in names if (value := dotenv.get(name))}


def engine_environment(dotenv: Mapping[str, str | None], *, domain: str, search_key: str, engine_key: str
                       ) -> tuple[dict[str, str], list[dict[str, str]]]:
    """(secrets by name, the container's env)"""
    hosted = {"PROVIDER_LLM": "azure", "PROVIDER_OCR": "azure", "PROVIDER_SEARCH": "azure", **CAPS, "JUDGE_VOTES": "1",
              "JOB_TIMEOUT_MINUTES": "30", "ENGINE_DIR": "/engine", "KNOWLEDGE_DIR": f"/app/{PACK}",
              "KEEPALIVE_URL": f"https://{ENGINE}.internal.{domain}/health", **limit_settings(dotenv)}
    return dz.api_environment({**dotenv, "AZURE_SEARCH_KEY": search_key, "ENGINE_KEY": engine_key}, hosted)


def gateway_environment(dotenv: Mapping[str, str | None], domain: str) -> list[dict[str, str]]:
    return [{"name": "GATEWAY_ENGINE_URL", "value": f"https://{ENGINE}.internal.{domain}"},
            {"name": "GATEWAY_ENGINE_KEY", "secretRef": "engine-key"},
            {"name": "GATEWAY_VISITOR_KEY", "secretRef": "visitor-key"},
            {"name": "GATEWAY_SITES", "value": SITE},
            *({"name": name, "value": value} for name, value in limit_settings(dotenv).items())]


def app_spec(*, image: str, env_id: str, identity_id: str, external: bool, port: int, cpu: float, memory: str,
             app_secrets: Mapping[str, str], env: list[dict[str, str]], mounts: Mapping[str, tuple[str, str]],
             rules: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """mounts: {path in the container: (the environment's name for the share, the folder in it)}"""
    return {
        "location": LOCATION,
        "identity": {"type": "UserAssigned", "userAssignedIdentities": {identity_id: {}}},
        "properties": {
            "managedEnvironmentId": env_id,
            "configuration": {
                "activeRevisionsMode": "Single",
                "ingress": {"external": external, "targetPort": port, "transport": "http", "allowInsecure": False},
                "registries": [{"server": image.split("/", 1)[0], "identity": identity_id}],
                # The platform pulls the image with it. The code in the container cannot use it.
                "identitySettings": [{"identity": identity_id, "lifecycle": "None"}],
                "secrets": [{"name": name, "value": value} for name, value in app_secrets.items()],
            },
            "template": {
                # A name of its own each time, so changed keys start a new version too.
                "revisionSuffix": f"r{int(time.time()):x}",
                "containers": [{
                    "name": "app", "image": image, "env": env, "resources": {"cpu": cpu, "memory": memory},
                    "volumeMounts": [{"volumeName": share, "mountPath": path, "subPath": folder}
                                     for path, (share, folder) in mounts.items()],
                }],
                "scale": {"minReplicas": 0, "maxReplicas": 1, "cooldownPeriod": 300, "rules": list(rules)},
                "volumes": [{"name": share, "storageType": "AzureFile", "storageName": share, "mountOptions": MOUNT_OPTIONS}
                            for share in sorted({share for share, _ in mounts.values()})],
            },
        },
    }


# Any rule of one's own replaces the platform's rule for requests, so that one is here too.
ENGINE_RULES = (
    {"name": "visitors", "http": {"metadata": {"concurrentRequests": "10"}}},
    {"name": "daily-deletion", "custom": {"type": "cron", "metadata": {
        "timezone": "Etc/UTC", "start": "0 4 * * *", "end": "5 4 * * *", "desiredReplicas": "1"}}},
)


def _problems(exc: ValidationError, prefix: str = "") -> str:
    """Which settings are wrong and why, without their values."""
    return "; ".join(f"{prefix}{str(e['loc'][0]).upper()}: {e['msg']}" for e in exc.errors())


def check_settings(dotenv: Mapping[str, str | None]) -> None:
    """The apps' own start-up checks, run here first: a setting they would refuse stops the deploy, not a container."""
    if missing := [name for name in NEEDED if not dotenv.get(name)]:
        raise SystemExit(f"Set {', '.join(missing)} in .env first.")
    try:
        Limits(**{name.removeprefix("PUBLIC_").lower(): value for name, value in limit_settings(dotenv).items()})  # type: ignore[arg-type]
    except ValidationError as exc:
        raise SystemExit(f"In .env: {_problems(exc, 'PUBLIC_')}") from None
    keys, env = engine_environment(dotenv, domain="example.com", search_key="k", engine_key="k" * 64)
    given = {e["name"].lower(): e["value"] if "value" in e else keys[e["secretRef"]] for e in env}
    try:
        check_safe(Settings(_env_file=None, **given | {"knowledge_dir": REPO_ROOT / PACK}))  # type: ignore[call-arg, arg-type]
        check_complete(GatewaySettings(engine_url="https://example.com", engine_key="k" * 64, sites=SITE))  # type: ignore[arg-type]
    except ValidationError as exc:
        raise SystemExit(f"In .env: {_problems(exc)}") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


# ---- Azure ----

def _address(kind: str) -> str:
    """Of a Microsoft.App resource in the management API."""
    return (f"https://management.azure.com/subscriptions/{dz.SUB}/resourceGroups/{dz.RG}/providers/Microsoft.App/{kind}"
            f"?api-version={dz.API_VERSION}")


def _put(kind: str, body: Mapping[str, Any]) -> None:
    """From a file only this user can read, deleted right after, because it may hold keys."""
    with tempfile.TemporaryDirectory() as folder:
        path = dz.write_spec(body, Path(folder))
        dz.az("rest", "--method", "PUT", "--url", _address(kind), "--body", f"@{path}", "-o", "none", subscription=False)


def _environment(query: str) -> str:
    return dz.out("containerapp", "env", "show", "-n", ENVIRONMENT, "-g", dz.RG, "--query", query, "-o", "tsv")


def _storage_key() -> str:
    return dz.out("storage", "account", "keys", "list", "-n", STORAGE, "-g", dz.RG, "--query", "[0].value", "-o", "tsv")


def live_secret(app: str, name: str) -> str | None:
    """A key the live app has, or None when there is no such app. Any error stops the script: a new key in place of
    one that could not be read would cut the two apps off from each other."""
    if app not in json.loads(dz.out("containerapp", "list", "-g", dz.RG, "--query", "[].name", "-o", "json")):
        return None
    return dz.out("containerapp", "secret", "show", "-n", app, "-g", dz.RG, "--secret-name", name, "--query", "value", "-o", "tsv")


def search_query_key(endpoint: str) -> str:
    """A Search key that can ask the index and change nothing. It has a name, so it can be withdrawn by itself."""
    at = ("--service-name", (urlsplit(endpoint).hostname or "").split(".")[0], "-g", dz.RG)
    for key in json.loads(dz.out("search", "query-key", "list", *at, "-o", "json")):
        if key["name"] == QUERY_KEY:
            return str(key["key"])
    dz.step(f"a Search key named {QUERY_KEY} that can only ask")
    return dz.out("search", "query-key", "create", "-n", QUERY_KEY, *at, "--query", "key", "-o", "tsv")


def deploy(app: str, spec: Mapping[str, Any]) -> None:
    """Create the app, or replace it as a whole, and wait until this version has started. One that refuses its settings
    never does."""
    wanted = f"{app}--{spec['properties']['template']['revisionSuffix']}"
    dz.step(f"{app}: {spec['properties']['template']['containers'][0]['image']}")
    _put(f"containerApps/{app}", spec)
    for _ in range(80):
        live = json.loads(dz.out("rest", "--method", "GET", "--url", _address(f"containerApps/{app}"), "--query",
                                 "properties.{state:provisioningState,ready:latestReadyRevisionName}", "-o", "json",
                                 subscription=False))
        if live["state"] == "Succeeded" and live["ready"] == wanted:
            return
        if live["state"] == "Failed":
            break
        time.sleep(5)
    raise SystemExit(f"{wanted} has not started. The reason is in one of these:\n"
                     f"  az containerapp logs show -n {app} -g {dz.RG} --type system\n"
                     f"  az containerapp logs show -n {app} -g {dz.RG} --type console")


def image_ref(kind: str) -> str:
    tag = TAG or dz.image_tag(status=dz.git("status", "--porcelain", "--untracked-files=no"),
                              sha=dz.git("rev-parse", "--short", "HEAD").strip())
    return f"{dz.ACR}.azurecr.io/spec-review-{kind}:{tag}"


# ---- the steps ----

def storage() -> None:
    if not dz.exists("storage", "account", "show", "-n", STORAGE, "-g", dz.RG):
        dz.step(f"storage account {STORAGE} in {LOCATION} (Standard LRS, HTTPS only, TLS 1.2, no public blobs)")
        dz.az("storage", "account", "create", "-n", STORAGE, "-g", dz.RG, "-l", LOCATION, "--sku", "Standard_LRS",
              "--kind", "StorageV2", "--https-only", "true", "--min-tls-version", "TLS1_2",
              "--allow-blob-public-access", "false", "-o", "none")
    share = ("--storage-account", STORAGE, "-g", dz.RG, "-n", SHARE)
    if dz.out("storage", "share-rm", "exists", *share, "--query", "exists", "-o", "tsv") != "true":
        dz.step(f"file share {SHARE} (at most {SHARE_GIB} GiB)")
        dz.az("storage", "share-rm", "create", *share, "--quota", str(SHARE_GIB), "-o", "none")
    elif int(dz.out("storage", "share-rm", "show", *share, "--query", "shareQuota", "-o", "tsv")) < SHARE_GIB:
        dz.step(f"file share {SHARE}: at most {SHARE_GIB} GiB from now on")
        dz.az("storage", "share-rm", "update", *share, "--quota", str(SHARE_GIB), "-o", "none")
    key = _storage_key()
    dz.step(f"its folders: {', '.join(FOLDERS)}")
    for folder in FOLDERS:
        dz.az("storage", "directory", "create", "--account-name", STORAGE, "--share-name", SHARE, "-n", folder, "-o", "none",
              subscription=False, env={"AZURE_STORAGE_KEY": key})


def environment() -> None:
    if not dz.exists("containerapp", "env", "show", "-n", ENVIRONMENT, "-g", dz.RG):
        dz.step(f"Container Apps environment {ENVIRONMENT} in {LOCATION} (pay per use, no log workspace)")
        dz.az(*dz.environment_create_args(ENVIRONMENT, LOCATION), "-o", "none")
    key = _storage_key()
    for name, mode in ((SHARE, "ReadWrite"), (READ_ONLY, "ReadOnly")):
        dz.step(f"the share in it as {name} ({mode})")
        _put(f"managedEnvironments/{ENVIRONMENT}/storages/{name}", {"properties": {"azureFile": {
            "accountName": STORAGE, "accountKey": key, "shareName": SHARE, "accessMode": mode}}})


def images() -> None:
    refs = {kind: image_ref(kind) for kind in ("engine", "gateway")}
    token = json.loads(dz.out("acr", "login", "-n", dz.ACR, "--expose-token", "-o", "json"))["accessToken"]
    for kind, ref in refs.items():
        dz.step(f"put {ref} together and push it")
        build_image.build(kind, ref, token)


def _common(kind: str) -> dict[str, Any]:
    return {"image": dz.require_image(image_ref(kind)), "env_id": _environment("id"),
            "identity_id": dz.out("identity", "show", "-n", dz.IDENTITY, "-g", dz.RG, "--query", "id", "-o", "tsv")}


def engine() -> None:
    dotenv = dotenv_values(REPO_ROOT / ".env")
    keys, env = engine_environment(dotenv, domain=_environment("properties.defaultDomain"),
                                   search_key=search_query_key(dotenv["AZURE_SEARCH_ENDPOINT"] or ""),
                                   engine_key=live_secret(ENGINE, "engine-key") or secrets.token_hex(32))
    deploy(ENGINE, app_spec(**_common("engine"), external=False, port=8000, cpu=1.0, memory="2Gi", app_secrets=keys, env=env,
                            mounts={"/engine": (SHARE, "engine")}, rules=ENGINE_RULES))


def gateway() -> None:
    engine_key = live_secret(ENGINE, "engine-key")
    if engine_key is None:
        raise SystemExit("There is no engine for the gateway to talk to. Run the engine step first.")
    keys = {"engine-key": engine_key, "visitor-key": live_secret(GATEWAY, "visitor-key") or secrets.token_hex(32)}
    env = gateway_environment(dotenv_values(REPO_ROOT / ".env"), _environment("properties.defaultDomain"))
    deploy(GATEWAY, app_spec(**_common("gateway"), external=True, port=8080, cpu=0.25, memory="0.5Gi", app_secrets=keys, env=env,
                             mounts={"/published": (READ_ONLY, "engine/published"), "/visitors": (SHARE, "visitors")}))


# ---- from outside ----

def answers(url: str) -> tuple[int, Any]:
    """(the HTTP status, the JSON or None), with status 0 when nothing answers."""
    try:
        with httpx.Client(timeout=60.0, **CLIENT) as client:
            reply = client.get(url)
        return reply.status_code, reply.json()
    except httpx.HTTPError:
        return 0, None
    except ValueError:
        return reply.status_code, None


def look_from_outside() -> None:
    """What the internet sees: a gateway that answers, and no engine."""
    domain = _environment("properties.defaultDomain")
    address = f"https://{GATEWAY}.{domain}"
    for _ in range(12):
        status, limits = answers(f"{address}/limits")
        if status == 200:
            break
        time.sleep(5)
    else:
        raise SystemExit(f"The gateway does not answer at {address}/limits.")
    if answers(f"https://{ENGINE}.internal.{domain}/health")[0] == 200:
        raise SystemExit("The engine is reachable from the internet, and it must not be. Close it with:\n"
                         f"  az containerapp ingress disable -n {ENGINE} -g {dz.RG}")
    print(f"\nThe gateway answers at {address} and takes uploads of up to {limits['pages']} pages right now. "
          "The engine does not answer from here, as it should.\n"
          f"Connect the site:  uv run python scripts/deploy_site.py --api {address} --site <site id>\n"
          f"Close the door:    az containerapp ingress disable -n {GATEWAY} -g {dz.RG}")


STEPS = {"storage": storage, "environment": environment, "images": images, "engine": engine, "gateway": gateway}


def main(argv: Sequence[str] | None = None) -> None:
    global TAG
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("steps", nargs="*", metavar="step", help=f"any of {', '.join(STEPS)} (default: all)")
    parser.add_argument("--tag", help="for engine and gateway: images already in the registry (default: this commit)")
    args = parser.parse_args(argv)
    TAG = args.tag
    if unknown := sorted(set(args.steps) - set(STEPS)):
        raise SystemExit(f"Unknown step {', '.join(unknown)}; the steps are {', '.join(STEPS)}.")
    dz.SUB = os.environ.get("AZURE_SUBSCRIPTION_ID", "")
    if not dz.SUB:
        raise SystemExit("Set AZURE_SUBSCRIPTION_ID to the subscription that hosts the service.")
    check_settings(dotenv_values(REPO_ROOT / ".env"))
    steps = args.steps or list(STEPS)
    for name, run in STEPS.items():
        if name in steps:
            print(f"[{name}]", flush=True)
            run()
    if "gateway" in steps:
        look_from_outside()


if __name__ == "__main__":
    main()
