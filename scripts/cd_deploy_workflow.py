"""Hosted application deployment only; no Terraform, ARM writes or private-plan access."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import time

import yaml
import aks_run as app
import azure_supervised as ops
import cd_plan_workflow as flow
from cd_github_adapter import GitHubReadAdapter
from cd_plan_contract import canonical, decode, digest, identifier, matching, require
from configure_demo_secrets import configure
from ghcr_check import inspect as registry
from release_gate import ci_evidence
from storage_connectivity_test import confirmation_matches, outward_ip, summary

WORKFLOW = ".github/workflows/azure-deploy.yml"
NAMESPACES = {"wordle-demo", "wordle-observability"}
ADMIN_KINDS = {"Namespace", "Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding", "IngressClass"}


def workdir():
    return ops.external(Path(os.environ["RUNNER_TEMP"]) / ("wordle-deploy-"+os.environ["GITHUB_RUN_ID"]+"-1"))


def config():
    e=os.environ
    require(e.get("GITHUB_REPOSITORY")=="lromerob/wordle" and e.get("GITHUB_REF")==flow.BRANCH
            and e.get("GITHUB_ACTOR")=="lromerob" and e.get("GITHUB_EVENT_NAME")=="workflow_dispatch"
            and e.get("GITHUB_RUN_ATTEMPT")=="1" and e.get("WORDLE_DEPLOY_ENABLED")=="true"
            and e.get("GITHUB_WORKFLOW_REF")=="lromerob/wordle/"+WORKFLOW+"@"+flow.BRANCH,
            "Unauthorized hosted deployment")
    matching(r"[a-f0-9]{40}",e.get("APPROVED_SHA"));require(e.get("GITHUB_SHA")==e["APPROVED_SHA"],"Source differs")
    for key in ("CI_RUN","GITHUB_RUN_ID","CONFIRMATION_ISSUE"): matching(r"[1-9][0-9]*",e.get(key))
    for key in ("ARM_CLIENT_ID","DEPLOY_CLIENT_ID","DEPLOY_PRINCIPAL_ID","ARM_TENANT_ID","ARM_SUBSCRIPTION_ID"):identifier(e.get(key))
    require(e["ARM_CLIENT_ID"]==e["DEPLOY_CLIENT_ID"] and e["ARM_CLIENT_ID"] not in
            {e.get("PLAN_CLIENT_ID"),e.get("APPLY_CLIENT_ID"),e.get("DIAGNOSTIC_CLIENT_ID")},"Separate deployment identity required")
    require(all(e.get(k) for k in ("PLAN_CLIENT_ID","APPLY_CLIENT_ID","DIAGNOSTIC_CLIENT_ID")),"Identity exclusions unavailable")
    require(e.get("DEPLOY_ACKNOWLEDGED")=="true","Explicit deployment, synthetic writes and fault acknowledgement required")
    values=decode(e.get("PLAN_VARIABLES_JSON",""));ops.validate_inputs(values,flow.BACKEND);ops.validate_oidc(values,e)
    require(values["subscription_id"]==e["ARM_SUBSCRIPTION_ID"] and values["tenant_id"]==e["ARM_TENANT_ID"],"Target differs")
    passwords=[e.get(k,"") for k in ("WORDLE_DEMO_ADMIN_PASSWORD","WORDLE_DEMO_APP_PASSWORD","WORDLE_GRAFANA_DEMO_PASSWORD")]
    require(all(len(p)>=32 for p in passwords) and len(set(passwords))==3,"Three distinct external synthetic passwords required")
    for key in ("BACKEND_DIGEST","FRONTEND_DIGEST"):matching(r"sha256:[a-f0-9]{64}",e.get(key))
    return values


def check():
    config();ci_evidence(os.environ["CI_RUN"],os.environ["APPROVED_SHA"])
    api=GitHubReadAdapter();env=api.environment("wordle-azure-demo")
    require(env.get("can_admins_bypass") is False and any(r.get("type")=="required_reviewers" and
        any(x.get("reviewer",{}).get("id")==69647965 for x in r.get("reviewers",[])) for r in env.get("protection_rules",[])),"Owner-protected environment required")
    policy=api.branch_policies("wordle-azure-demo")
    require(policy["total_count"]==1 and policy["branch_policies"][0]["name"]==flow.BRANCH.removeprefix("refs/heads/")
            and policy["branch_policies"][0]["type"]=="branch","Unexpected environment branch policy")


def cluster(values, *, ready=True):
    c=ops.az("aks","show","--subscription",values["subscription_id"],"--resource-group",values["resource_group_name"],"--name",values["cluster_name"])
    expected="/subscriptions/"+values["subscription_id"]+"/resourceGroups/"+values["resource_group_name"]+"/providers/Microsoft.ContainerService/managedClusters/"+values["cluster_name"]
    require(c.get("id","").lower()==expected.lower() and c.get("tags",{}).get("project")=="wordle"
            and (not ready or c.get("provisioningState")=="Succeeded") and c.get("disableLocalAccounts") is True
            and c.get("aadProfile",{}).get("managed") is True and c["aadProfile"].get("enableAzureRbac") is False,
            "AKS target/authentication/state incompatible")
    return c


def boundary(c):
    p=decode(canonical(c["apiServerAccessProfile"]))
    ranges=p.get("authorizedIpRanges",[])
    require(ranges and p.get("enablePrivateCluster",False) is False,"Restricted public API required")
    for value in ranges:
        net=ipaddress.ip_network(value,strict=True)
        require(net.version==4 and net.prefixlen==32 and net.network_address.is_global,"Only explicit public /32 API exceptions supported")
    p["authorizedIpRanges"]=sorted(ranges);return p


def opened(base,ip):
    p=decode(canonical(base));require(ip+"/32" not in p["authorizedIpRanges"],"Ambiguous existing runner exception")
    p["authorizedIpRanges"]=sorted(p["authorizedIpRanges"]+[ip+"/32"]);return p


def journal():
    j=decode((workdir()/"api.json").read_bytes())
    require(j["run"]==os.environ["GITHUB_RUN_ID"] and j["sha"]==os.environ["GITHUB_SHA"],"Journal differs")
    return j


def close_instructions(j):
    summary("Operator CLOSE API (not Storage): restore exactly $WordleApiBaseline captured before opening. "
            "Run az aks update --subscription $ExpectedSubscription -g $WordleGroup -n $WordleCluster "
            "--api-server-authorized-ip-ranges ($WordleApiBaseline -join ',') --only-show-errors -o none; "
            "verify authorizedIpRanges AND other API settings against the original snapshot. Runner loss never proves closure.")


def tools(c):
    client=decode(app.command(["kubectl","version","--client","-o","json"]).stdout)["clientVersion"]["gitVersion"]
    require(client=="v1.35.3" and re.fullmatch(r"1\.(34|35|36)\.[0-9]+",c.get("kubernetesVersion","")),"kubectl/server versions incompatible")
    require(b"v0.2.22" in app.command(["kubelogin","--version"]).stdout,"kubelogin version differs")
    version=ops.az("version")["azure-cli"]
    require(tuple(map(int,version.split("."))) >= (2,61,0),"Azure CLI too old")


def prepare():
    values=config();ops.authenticate(values);a=ops.az("account","show")
    require(a.get("user",{}).get("type")=="servicePrincipal" and a["user"].get("name","").lower()==os.environ["DEPLOY_CLIENT_ID"],"Wrong effective OIDC identity")
    c=cluster(values);tools(c)
    base=boundary(c);require(base["authorizedIpRanges"]==sorted(values["api_authorized_cidrs"]),"API baseline differs from Terraform inputs")
    ip=outward_ip();opened(base,ip)
    work=workdir();work.mkdir(mode=0o700,parents=False,exist_ok=False)
    (work/"variables.json").write_bytes(canonical(values));os.chmod(work/"variables.json",0o600)
    j={"run":os.environ["GITHUB_RUN_ID"],"sha":os.environ["GITHUB_SHA"],"baseline":base,"ip":ip,"nonce":secrets.token_hex(16),"started":flow.stamp(flow.now()),"inputs_sha256":digest(canonical(values))}
    j["phrase"]=f"WORDLE-DEPLOY-API-READY {j['run']} 1 {j['sha']} {ip} {j['nonce']}"
    (work/"api.json").write_bytes(canonical(j))
    summary(f"DEPLOY PREPARE run {j['run']} attempt1 IPv4 {ip} nonce {j['nonce']}; baseline SHA256 {digest(canonical(base))}")
    summary("Operator: snapshot API settings and verify original authorized /32; add only "+ip+"/32 manually, verify exact union, then post in issue #"+os.environ["CONFIRMATION_ISSUE"]+":\n"+j["phrase"])
    summary("PowerShell OPEN after snapshot: az aks update --subscription $ExpectedSubscription -g $WordleGroup -n $WordleCluster --api-server-authorized-ip-ranges (($WordleApiBaseline + '"+ip+"/32') -join ',') --only-show-errors -o none")
    close_instructions(j)


def wait_open():
    values=config();j=journal();require(j["inputs_sha256"]==digest(canonical(values)),"Inputs changed")
    api=GitHubReadAdapter();url="https://api.github.com/repos/lromerob/wordle/issues/"+os.environ["CONFIRMATION_ISSUE"]
    deadline=time.monotonic()+600
    while time.monotonic()<deadline:
        matches=[c for c in api.comments(os.environ["CONFIRMATION_ISSUE"]) if confirmation_matches(c,j["phrase"],j["started"],url) and c.get("user",{}).get("id")==69647965]
        require(len(matches)<=1,"Duplicate API confirmation")
        if matches:
            require(time.monotonic()<deadline and outward_ip()==j["ip"] and boundary(cluster(values))==opened(j["baseline"],j["ip"]),"API opening not independently verified")
            j["opening_verified"]=True;(workdir()/"api.json").write_bytes(canonical(j));return
        time.sleep(15)
    raise ValueError("API opening timed out; operator must close manually")


def release(work):
    """Freeze this checkout's manifest graph with exact CI-SHA images outside the checkout."""
    refs={c:"ghcr.io/lromerob/wordle-"+c+"@"+os.environ[c.upper()+"_DIGEST"] for c in ("backend","frontend")}
    for ref in refs.values():require(registry(ref)["revision"]==os.environ["APPROVED_SHA"],"Image revision differs from approved source")
    target=work/"k8s";shutil.copytree(ops.ROOT/"k8s",target)
    profile=target/"aks-full";path=profile/"kustomization.yaml";k=yaml.safe_load(path.read_text())
    lock=decode((profile/"images.lock.json").read_bytes());lock["source_commit"]=os.environ["APPROVED_SHA"]
    for c,ref in refs.items():
        items=[x for x in k["images"] if x["name"]=="wordle-fin0507-"+c];require(len(items)==1,"Image selector differs")
        items[0]["newName"]=ref.split('@')[0];items[0]["digest"]=ref.split('@')[1];items[0].pop("newTag",None)
        lock["images"][ref.split('@')[0]]=ref
    path.write_text(yaml.safe_dump(k,sort_keys=False));(profile/"images.lock.json").write_bytes(canonical(lock))
    rendered=app.command(["kubectl","kustomize",profile]).stdout
    objects=[d for d in yaml.safe_load_all(rendered) if d]
    # The human administrator installs namespaces/RBAC/IngressClass first; runner cannot grant privileges.
    objects=[d for d in objects if d["kind"] not in ADMIN_KINDS]
    require(objects and all(d["metadata"].get("namespace") in NAMESPACES for d in objects),"Unexpected deployment scope")
    return profile,canonical({"apiVersion":"v1","kind":"List","items":objects}),refs


def deploy():
    values=config();j=journal();require(j.get("opening_verified") is True and j["inputs_sha256"]==digest(canonical(values))
        and outward_ip()==j["ip"] and boundary(cluster(values))==opened(j["baseline"],j["ip"]),"Verified API context changed")
    work=workdir();profile,rendered,refs=release(work);kube=work/"aks.kubeconfig";context="wordle-hosted-supervised"
    app.command(["az","aks","get-credentials","--subscription",values["subscription_id"],"-g",values["resource_group_name"],"-n",values["cluster_name"],"--file",kube,"--context",context,"--only-show-errors"])
    os.chmod(kube,0o600);app.command(["kubelogin","convert-kubeconfig","-l","azurecli","--kubeconfig",kube])
    c=app.Cluster(kube,context,values["subscription_id"],values["resource_group_name"],values["cluster_name"])
    who=decode(c.call("auth","whoami","-o","json"));require(who["status"]["userInfo"]["username"]==os.environ["DEPLOY_PRINCIPAL_ID"],"Kubernetes subject differs from dedicated principal")
    nodes=decode(c.call("get","nodes","-o","json"))["items"]
    require(nodes and all(any(x["type"]=="Ready" and x["status"]=="True" for x in n["status"]["conditions"]) for n in nodes),"Nodes not Ready")
    for ns in NAMESPACES:
        obj=decode(c.call("get","namespace",ns,"-o","json"));expected="private-postgres-demo" if ns=="wordle-demo" else "private-observability-demo"
        require(obj["metadata"].get("labels",{}).get("wordle.environment")==expected,"Wrong administrative namespace")
        require(not decode(c.call("-n",ns,"get","secrets,pvc,deployments,statefulsets,daemonsets","-o","json"))["items"],"Fresh demo required; refusing existing secrets/data/workloads")
    session=app.Session(c,work/"evidence",profile/"images.lock.json")
    failure = None
    stage = "configure"
    try:
        configure(kube,context)
        stage = "prepare_observability"
        from validation import prepare as prepare_observability
        prepare_observability(app.command,c.prefix,namespace_exists=True)
        stage = "apply_release"
        app.command([*c.prefix,"apply","--dry-run=server","-f","-"],data=rendered)
        app.command([*c.prefix,"apply","-f","-"],data=rendered)
        session.record("hosted_release_applied")
        stage = "acceptance"
        session.exercise()
        (work/"evidence/release.json").write_bytes(canonical({"sha":os.environ["APPROVED_SHA"],"ci":os.environ["CI_RUN"],"images":refs,"manifest_sha256":digest(rendered)}))
    except BaseException as error:
        failure = error
        raise
    finally:
        cleanup_errors = []
        cleanup_status = {}
        cleanup_failure = None
        for operation, action in (("close_session", session.close), ("request_api_closure", lambda:close_instructions(j))):
            try:
                action()
                cleanup_status[operation] = True
            except BaseException as error:
                cleanup_status[operation] = False
                cleanup_failure = cleanup_failure or error
                cleanup_errors.append({"stage":"cleanup","operation":operation,"category":type(error).__name__})
        evidence = work/"evidence"
        path = evidence/"result.json"
        report = {}
        try:
            evidence.mkdir(exist_ok=True)
            if path.exists(): report = decode(path.read_bytes())
        except BaseException as error:
            cleanup_failure = cleanup_failure or error
            cleanup_errors.append({"stage":"cleanup","operation":"read_partial_result","category":type(error).__name__})
        report.update(result="FAIL" if failure or cleanup_errors else "PASS",scope="real AKS deploy and acceptance")
        if failure and "error" not in report:
            report["error"] = {"stage":stage,"operation":stage,"category":type(failure).__name__}
        report.setdefault("cleanup", {}).update(cleanup_status)
        if cleanup_errors:
            report["cleanup"].setdefault("errors", []).extend(cleanup_errors)
            if "error" not in report: report["error"] = cleanup_errors[0]
        try: path.write_bytes(canonical(report))
        except BaseException:
            if failure is None: raise
        if failure is None and cleanup_failure is not None: raise cleanup_failure



def finish():
    work=workdir();path=work/"api.json"
    if not path.exists():summary("No prepared API request; operator independently checks any manual changes.");return
    j=journal();close_instructions(j)
    try:
        values=decode((work/"variables.json").read_bytes());deadline=time.monotonic()+600
        while time.monotonic()<deadline:
            if boundary(cluster(values,ready=False))==j["baseline"]:
                summary("FINISH PASS: exact API baseline independently verified. Storage untouched; DESTROY remains independent.");return
            time.sleep(15)
        raise ValueError("SECURITY RESTORATION PENDING: API baseline not restored")
    finally:
        for name in ("variables.json","aks.kubeconfig"):
            p=work/name
            if p.exists():p.unlink()


def main():
    p=argparse.ArgumentParser();p.add_argument("stage",choices=("check","prepare","wait-open","deploy","finish"));a=p.parse_args()
    try:globals()[a.stage.replace('-','_')]()
    except BaseException:
        print("Hosted DEPLOY failed/refused; sensitive output withheld. Close API exception manually; no automatic retry.",file=sys.stderr);return 1
    return 0

if __name__=="__main__":sys.exit(main())
