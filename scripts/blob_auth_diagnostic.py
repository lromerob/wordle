"""Synthetic Blob authorization only; no Terraform or historical artifacts."""
import argparse
import base64
import os
from pathlib import Path
import secrets
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import cd_plan_workflow as flow
from cd_plan_contract import canonical, decode, digest, identifier, matching, require
from cd_github_adapter import GitHubReadAdapter
from release_gate import ci_evidence
from storage_connectivity_test import NoRedirect, outward_ip, summary

WORKFLOW = ".github/workflows/blob-auth-diagnostic.yml"
PAYLOAD = b'{"synthetic":true,"purpose":"wordle-blob-authorization"}'
AUTH_CODE = "AuthorizationPermissionMismatch"


def config():
    e = os.environ
    require(e.get("GITHUB_REPOSITORY") == "lromerob/wordle" and e.get("GITHUB_REF") == flow.BRANCH
            and e.get("GITHUB_ACTOR") == "lromerob" and e.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and e.get("GITHUB_WORKFLOW_REF") == "lromerob/wordle/" + WORKFLOW + "@" + flow.BRANCH
            and e.get("GITHUB_RUN_ATTEMPT") == "1", "Unauthorized diagnostic context")
    matching(r"[a-f0-9]{40}", e.get("APPROVED_SHA")); require(e.get("GITHUB_SHA") == e["APPROVED_SHA"], "SHA mismatch")
    for key in ("GITHUB_RUN_ID", "CI_RUN", "CONFIRMATION_ISSUE"): matching(r"[1-9][0-9]*", e.get(key))
    for key in ("ARM_SUBSCRIPTION_ID", "ARM_TENANT_ID", "PLAN_CLIENT_ID", "APPLY_CLIENT_ID"): identifier(e.get(key))
    require(e["PLAN_CLIENT_ID"] != e["APPLY_CLIENT_ID"], "Separate clients required")
    return {"subscription_id": e["ARM_SUBSCRIPTION_ID"], "tenant_id": e["ARM_TENANT_ID"],
            "plan_client": e["PLAN_CLIENT_ID"], "apply_client": e["APPLY_CLIENT_ID"]}


def check():
    config(); ci_evidence(os.environ["CI_RUN"], os.environ["APPROVED_SHA"])
    api = GitHubReadAdapter(); e = api.environment("wordle-azure-demo")
    require(e.get("can_admins_bypass") is False and any(r.get("type") == "required_reviewers" and
            any(x.get("reviewer", {}).get("id") == 69647965 for x in r["reviewers"]) for r in e["protection_rules"]), "Protected environment required")
    policies = api.branch_policies("wordle-azure-demo")["branch_policies"]
    require([(x["name"], x["type"]) for x in policies] == [(flow.BRANCH.removeprefix("refs/heads/"), "branch")], "Unexpected branch policy")


def paths(j):
    matching(r"[a-f0-9]{32}", j.get("nonce")); matching(r"[1-9][0-9]*", j.get("run"))
    stem = "synthetic-blob-auth-" + j["run"] + "-1-" + j["nonce"]
    return {"plan": "plans/" + stem + "/object.json", "coord": "coordination/" + stem + "/object.json",
            "absent": "coordination/" + stem + "/absent.json"}


def save(j): (flow.workdir() / "firewall.json").write_bytes(canonical(j))


def inventory():
    if (flow.workdir() / "firewall.json").exists():
        j = flow.journal_for_run()
        summary("Exact synthetic cleanup paths: " + str(paths(j)))
        flow.closing_instructions(j)
        summary("Cleanup is HUMAN, not automatic. GET/DELETE only these paths; revoke temporary permission. No CD identity has delete rights.")


def prepare():
    values = config(); flow.ops.authenticate(values); identities = {}
    for label, name, key in (("PLAN", "wordle-terraform-plan", "plan_client"), ("APPLY", "wordle-terraform-apply", "apply_client")):
        i = flow.ops.az("identity", "show", "--name", name, "--resource-group", flow.GROUP,
                        "--subscription", values["subscription_id"])
        require(i["clientId"] == values[key] and i["tenantId"] == values["tenant_id"], "Identity mismatch")
        identifier(i["principalId"]); identities[label] = {"client": i["clientId"], "principal": i["principalId"]}
    require(identities["PLAN"]["principal"] != identities["APPLY"]["principal"], "Distinct principals required")
    flow.workdir().mkdir(mode=0o700, parents=False, exist_ok=False)
    baseline = flow.boundary(flow.account())
    require(baseline["rules"]["defaultAction"] == "Deny" and len(baseline["rules"]["ipRules"]) == 1
            and baseline["allowSharedKeyAccess"] is False and baseline["allowBlobPublicAccess"] is False
            and baseline["publicNetworkAccess"] == "Enabled" and baseline["enableHttpsTrafficOnly"] is True
            and baseline["minimumTlsVersion"] == "TLS1_2", "Unexpected baseline")
    ip = outward_ip(); require(not any(x["ipAddressOrRange"] in (ip, ip + "/32") for x in baseline["rules"]["ipRules"]), "IP already allowed")
    nonce = secrets.token_hex(16)
    phrase = f"WORDLE-BLOB-AUTH-READY {os.environ['GITHUB_RUN_ID']} 1 {os.environ['GITHUB_SHA']} {ip} {nonce}"
    j = {"run": os.environ["GITHUB_RUN_ID"], "sha": os.environ["GITHUB_SHA"], "nonce": nonce, "ip": ip,
         "started": flow.stamp(flow.now()), "baseline": baseline, "phrase": phrase,
         "inputs_sha256": digest(canonical(values)), "identities": identities, "results": [], "possible_objects": []}
    save(j); inventory()
    summary("PREPARE IPv4 " + ip + "; nonce " + nonce + "; run " + j["run"] + "; attempt 1; SHA " + j["sha"])
    summary("After manual opening AND cleanup readiness verification, post in issue #" + os.environ["CONFIRMATION_ISSUE"] + ": " + phrase)
    summary("OPEN: az storage account network-rule add -g " + flow.GROUP + " --account-name " + flow.ACCOUNT + " --subscription $ExpectedSubscription --ip-address " + ip + " --only-show-errors --output none")
    flow.closing_instructions(j)


def credential(label, j):
    values = config(); expected = j["identities"][label]
    desired = (Path(os.environ["RUNNER_TEMP"]) / ("wordle-blob-" + label.lower() + "-" + j["run"])).resolve()
    require(Path(os.environ["AZURE_CONFIG_DIR"]).resolve() == desired, "Session directory mismatch")
    a = flow.ops.az("account", "show")
    require(a.get("id") == values["subscription_id"] and a.get("tenantId") == values["tenant_id"]
            and a.get("user", {}).get("type") == "servicePrincipal" and a["user"].get("name", "").lower() == expected["client"].lower(), "Wrong CLI identity")
    token = flow.ops.az("account", "get-access-token", "--resource", "https://storage.azure.com/")["accessToken"]
    body = token.split(".")[1]; claims = decode(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    require(claims.get("appid", claims.get("azp")) == expected["client"] and claims.get("oid") == expected["principal"]
            and claims.get("tid") == values["tenant_id"] and claims.get("aud", "").rstrip("/") == "https://storage.azure.com"
            and claims.get("exp", 0) > time.time() + 60, "Wrong token claims")
    summary("Identity " + label + " CLI/client/principal/tenant bound; session isolated")
    return token  # Azure validates signature on the positive operation; claims alone are not authentication.


class Blob:
    def __init__(self, token, allowed): self.token, self.allowed = token, set(allowed)
    def request(self, method, name, data=None, headers=None):
        require(name in self.allowed and method in {"GET", "PUT", "DELETE"}, "Outside exact synthetic inventory")
        h = {"Authorization": "Bearer " + self.token, "x-ms-version": "2023-11-03",
             "x-ms-date": flow.now().strftime("%a, %d %b %Y %H:%M:%S GMT")}
        if method == "PUT": h["x-ms-blob-type"] = "BlockBlob"
        h.update(headers or {})
        req = urllib.request.Request("https://" + flow.ACCOUNT + ".blob.core.windows.net/" + flow.CONTAINER + "/" + name, data=data, headers=h, method=method)
        try:
            with urllib.request.build_opener(NoRedirect()).open(req, timeout=30) as r:
                return r.status, None, r.read(4096), r.headers.get("ETag")
        except urllib.error.HTTPError as error:
            code = error.headers.get("x-ms-error-code")
            if not code:
                try: code = ET.fromstring(error.read(4096)).findtext("Code")
                except ET.ParseError: code = None
            known = {AUTH_CODE, "ConditionNotMet", "BlobNotFound", "ContainerNotFound", "AuthorizationFailure", "AuthenticationFailed", "InvalidAuthenticationInfo", "IpAuthorizationFailure"}
            return error.code, code if code in known else "OTHER_AZURE_ERROR", b"", None


def exercise(label, j, blob):
    names = paths(j)
    def op(test, method, name, status, code=None, data=None, headers=None):
        if method == "PUT":
            j["possible_objects"] = sorted(set(j["possible_objects"] + [name])); save(j)
        actual, azure, raw, etag = blob.request(method, name, data, headers)
        j["results"].append({"identity": label, "test": test, "http": actual, "azure_code": azure}); save(j)
        summary(label + " " + test + " HTTP " + str(actual) + " Azure " + str(azure))
        if status == 403 and 200 <= actual < 300:
            summary("SECURITY_FAILURE: forbidden operation succeeded; remaining matrix stopped")
            raise ValueError("SECURITY FAILURE: forbidden operation succeeded; stop and clean exact inventory")
        require(actual == status and (code is None or azure == code), "Authorization result ambiguous or unexpected")
        if method == "GET" and status == 200: require(raw == PAYLOAD, "Synthetic content changed")
        return etag
    if label == "PLAN_CREATE":
        op("plan_create", "PUT", names["plan"], 201, data=PAYLOAD, headers={"If-None-Match": "*"})
        op("positive_plan_read", "GET", names["plan"], 200)
        op("coord_create_denied", "PUT", names["absent"], 403, AUTH_CODE, PAYLOAD, {"If-None-Match": "*"})
    elif label == "APPLY":
        op("positive_plan_read", "GET", names["plan"], 200)
        op("plan_overwrite_denied", "PUT", names["plan"], 403, AUTH_CODE, PAYLOAD)
        op("plan_delete_denied", "DELETE", names["plan"], 403, AUTH_CODE)
        etag = op("coord_create", "PUT", names["coord"], 201, data=PAYLOAD, headers={"If-None-Match": "*"})
        require(etag, "Missing initial ETag")
        op("positive_coord_read", "GET", names["coord"], 200)
        fresh = op("coord_valid_cas", "PUT", names["coord"], 201, data=PAYLOAD, headers={"If-Match": etag})
        require(fresh and fresh != etag, "CAS did not change ETag")
        op("coord_stale_cas", "PUT", names["coord"], 412, "ConditionNotMet", PAYLOAD, {"If-Match": etag})
        op("coord_after_cas", "GET", names["coord"], 200)
    else:
        require(label == "PLAN_DENY", "Unknown test block")
        op("positive_plan_read", "GET", names["plan"], 200)
        op("coord_modify_denied", "PUT", names["coord"], 403, AUTH_CODE, PAYLOAD)
        op("coord_delete_denied", "DELETE", names["coord"], 403, AUTH_CODE)


def run_block(label):
    values = config(); j = flow.journal_for_run()
    require(j["inputs_sha256"] == digest(canonical(values)), "Diagnostic inputs changed")
    require(j.get("opening_verified") is True and outward_ip() == j["ip"], "Unverified opening or changed IP")
    # APPLY has no account-control role. PLAN verifies ARM baseline before/after; same runner IP and positive Blob control apply to both.
    if label != "APPLY": require(flow.boundary(flow.account()) == flow.opened(j["baseline"], j["ip"]), "Firewall drift")
    expected = {"PLAN_CREATE": [], "APPLY": ["PLAN_CREATE"], "PLAN_DENY": ["PLAN_CREATE", "APPLY"]}
    require(j.get("completed", []) == expected[label], "Diagnostic sequence mismatch")
    token = credential("APPLY" if label == "APPLY" else "PLAN", j)
    exercise(label, j, Blob(token, paths(j).values()))
    j.setdefault("completed", []).append(label); save(j)
    if label == "PLAN_DENY": summary("Authorization matrix PASS; cleanup and firewall restoration STILL REQUIRED; no private leases used")


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("stage", choices=("check", "prepare", "wait-open", "plan-create", "apply", "plan-deny", "inventory", "finish")); args = parser.parse_args()
    try:
        if args.stage in {"plan-create", "apply", "plan-deny"}: run_block({"plan-create":"PLAN_CREATE", "apply":"APPLY", "plan-deny":"PLAN_DENY"}[args.stage])
        else: {"check":check, "prepare":prepare, "wait-open":lambda:flow.wait_open(config), "inventory":inventory, "finish":flow.finish}[args.stage]()
    except Exception:
        print("Blob diagnostic failed; raw details suppressed. Stop matrix; inspect exact synthetic inventory and restore firewall manually.", file=sys.stderr); return 1
    return 0

if __name__ == "__main__": sys.exit(main())
