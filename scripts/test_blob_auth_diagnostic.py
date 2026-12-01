"""Offline synthetic authorization regression; never authenticates or connects to Azure."""
import base64
import copy
import io
import json
import os
from pathlib import Path
import socket
import time
import unittest
from unittest.mock import patch
import yaml
import blob_auth_diagnostic as d


class MemoryBlob:
    def __init__(self): self.objects = {}; self.label = "PLAN"; self.calls = []; self.version = 0; self.fault = None
    def request(self, method, name, data=None, headers=None):
        self.calls.append((self.label, method, name, headers))
        if self.fault: return self.fault
        plan = name.startswith("plans/")
        permitted = (self.label == "PLAN" and plan and method in {"GET", "PUT"}) or (self.label == "APPLY" and (method == "GET" or (not plan and method == "PUT")))
        if not permitted: return 403, d.AUTH_CODE, b"", None
        if method == "GET":
            if name not in self.objects: return 404, "BlobNotFound", b"", None
            return 200, None, *self.objects[name]
        headers = headers or {}
        if headers.get("If-None-Match") == "*" and name in self.objects: return 412, "ConditionNotMet", b"", None
        if "If-Match" in headers and headers["If-Match"] != self.objects[name][1]: return 412, "ConditionNotMet", b"", None
        self.version += 1; etag = '"' + str(self.version) + '"'; self.objects[name] = (data, etag)
        return 201, None, b"", etag


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.j = {"run":"123", "nonce":"a"*32, "results":[], "possible_objects":[]}
        self.blob = MemoryBlob()
        for target in ("connect", "connect_ex"):
            p = patch.object(socket.socket, target, side_effect=AssertionError("Network forbidden")); p.start(); self.addCleanup(p.stop)
        for name in ("save", "summary"):
            p = patch.object(d, name); p.start(); self.addCleanup(p.stop)

    def run_sequence(self):
        d.exercise("PLAN_CREATE", self.j, self.blob)
        self.blob.label = "APPLY"; d.exercise("APPLY", self.j, self.blob)
        self.blob.label = "PLAN"; d.exercise("PLAN_DENY", self.j, self.blob)

    def test_complete_real_matrix_with_memory_boundary(self):
        self.run_sequence()
        self.assertEqual(len(self.j["results"]), 14)
        self.assertEqual(len(self.blob.objects), 2)
        self.assertEqual(set(self.j["possible_objects"]), set(d.paths(self.j).values()))
        stale = next(x for x in self.j["results"] if x["test"] == "coord_stale_cas")
        self.assertEqual((stale["http"], stale["azure_code"]), (412, "ConditionNotMet"))
        for _, _, _, h in self.blob.calls: self.assertNotIn("x-ms-lease-action", h or {})

    def test_existing_coordination_precedes_plan_denials(self):
        self.run_sequence(); names = d.paths(self.j)
        created = next(i for i,c in enumerate(self.blob.calls) if c[0] == "APPLY" and c[1] == "PUT" and c[2] == names["coord"])
        denied = next(i for i,c in enumerate(self.blob.calls) if c[0] == "PLAN" and c[1] == "DELETE")
        self.assertLess(created, denied)

    def test_excess_permission_fails_immediately(self):
        self.blob.fault = (201, None, b"", '"etag"')
        # Seed the positive read; only the forbidden write is made excessive.
        original = self.blob.request
        def request(method,name,data=None,headers=None):
            if method == "GET": return 200,None,d.PAYLOAD,'"etag"'
            return original(method,name,data,headers)
        self.blob.request = request
        with self.assertRaisesRegex(ValueError, "SECURITY FAILURE"): d.exercise("PLAN_CREATE",self.j,self.blob)
        self.assertEqual(len(self.j["results"]),3)

    def test_generic_403_404_and_401_are_not_authorization_evidence(self):
        for status,code in ((403,"AuthorizationFailure"),(403,"AuthenticationFailed"),(404,"BlobNotFound"),(401,"InvalidAuthenticationInfo")):
            blob=MemoryBlob(); original=blob.request
            def request(method,name,data=None,headers=None):
                if name.startswith("coordination/"):return status,code,b"",None
                return original(method,name,data,headers)
            blob.request=request
            with self.subTest(status=status,code=code), self.assertRaises(ValueError):d.exercise("PLAN_CREATE",copy.deepcopy(self.j),blob)

    def test_stale_cas_must_be_precondition_not_rbac(self):
        d.exercise("PLAN_CREATE",self.j,self.blob);self.blob.label="APPLY";original=self.blob.request
        def request(*args):
            result=original(*args)
            return (403,d.AUTH_CODE,b"",None) if result[0]==412 else result
        self.blob.request=request
        with self.assertRaises(ValueError):d.exercise("APPLY",self.j,self.blob)

    def test_possible_write_recorded_before_timeout_or_cancel(self):
        for error in (TimeoutError("private-secret"),KeyboardInterrupt()):
            blob=MemoryBlob()
            with patch.object(blob,"request",side_effect=error),self.assertRaises(type(error)):d.exercise("PLAN_CREATE",self.j,blob)
            self.assertIn(d.paths(self.j)["plan"],self.j["possible_objects"])

    def test_paths_reject_arbitrary_nonce_and_run(self):
        for key,value in (("nonce","../../historical"),("run","0"),("nonce","A"*32)):
            with self.assertRaises(ValueError):d.paths(dict(self.j,**{key:value}))
        self.assertEqual(len(set(d.paths(self.j).values())),3)
        self.assertNotEqual(d.paths(self.j),d.paths(dict(self.j,run="124")))

    def test_transport_refuses_objects_outside_exact_cleanup_inventory(self):
        b=d.Blob("synthetic-token",d.paths(self.j).values())
        for name in ("plans/history/approved.tfplan","coordination/backends/real.json"):
            with patch.object(d.urllib.request,"build_opener") as opener,self.assertRaises(ValueError):b.request("DELETE",name)
            opener.assert_not_called()

    def test_real_transport_sends_required_date_and_conditional_headers(self):
        import email.utils
        class Response:
            status=201;headers={"ETag":'"new"'}
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,limit):return b""
        name=d.paths(self.j)["plan"];blob=d.Blob("synthetic-token",[name])
        with patch.object(d.urllib.request,"build_opener") as factory:
            factory.return_value.open.return_value=Response()
            self.assertEqual(blob.request("PUT",name,d.PAYLOAD,{"If-None-Match":"*"})[0],201)
            request=factory.return_value.open.call_args.args[0]
            self.assertIsNotNone(email.utils.parsedate_to_datetime(request.get_header("X-ms-date")))
            self.assertEqual(request.get_header("X-ms-version"),"2023-11-03")
            self.assertEqual(request.get_header("If-none-match"),"*")
            self.assertEqual(request.get_header("X-ms-blob-type"),"BlockBlob")
            self.assertEqual(request.data,d.PAYLOAD)

    def test_real_transport_sanitizes_unknown_error_code(self):
        import urllib.error
        name=d.paths(self.j)["plan"];error=urllib.error.HTTPError("https://example.invalid",403,"private-message",{"x-ms-error-code":"private-unexpected-secret"},io.BytesIO(b""))
        with patch.object(d.urllib.request,"build_opener") as factory:
            factory.return_value.open.side_effect=error
            status,code,_,_=d.Blob("synthetic-token",[name]).request("GET",name)
            self.assertEqual((status,code),(403,"OTHER_AZURE_ERROR"))

    def env(self):
        return {"GITHUB_REPOSITORY":"lromerob/wordle","GITHUB_REF":d.flow.BRANCH,"GITHUB_ACTOR":"lromerob","GITHUB_EVENT_NAME":"workflow_dispatch","GITHUB_WORKFLOW_REF":"lromerob/wordle/"+d.WORKFLOW+"@"+d.flow.BRANCH,"GITHUB_RUN_ATTEMPT":"1","APPROVED_SHA":"a"*40,"GITHUB_SHA":"a"*40,"GITHUB_RUN_ID":"123","CI_RUN":"12","CONFIRMATION_ISSUE":"6","ARM_SUBSCRIPTION_ID":"11111111-1111-4111-8111-111111111111","ARM_TENANT_ID":"22222222-2222-4222-8222-222222222222","PLAN_CLIENT_ID":"33333333-3333-4333-8333-333333333333","APPLY_CLIENT_ID":"44444444-4444-4444-8444-444444444444","RUNNER_TEMP":"/tmp/diagnostic","AZURE_CONFIG_DIR":"/tmp/diagnostic/wordle-blob-plan-123"}

    def test_effective_identity_and_session_are_bound(self):
        env=self.env();self.j["identities"]={"PLAN":{"client":env["PLAN_CLIENT_ID"],"principal":"55555555-5555-4555-8555-555555555555"}}
        claims={"appid":env["PLAN_CLIENT_ID"],"oid":self.j["identities"]["PLAN"]["principal"],"tid":env["ARM_TENANT_ID"],"aud":"https://storage.azure.com","exp":time.time()+300}
        def az(*args):
            if args[:2]==("account","show"):return {"id":env["ARM_SUBSCRIPTION_ID"],"tenantId":env["ARM_TENANT_ID"],"user":{"type":"servicePrincipal","name":env["PLAN_CLIENT_ID"]}}
            token="head."+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")+".signature"
            return {"accessToken":token}
        with patch.dict(os.environ,env,clear=True),patch.object(d.flow.ops,"az",side_effect=az):
            self.assertIn("signature",d.credential("PLAN",self.j))
            claims["appid"]=env["APPLY_CLIENT_ID"]
            with self.assertRaises(ValueError):d.credential("PLAN",self.j)
            os.environ["AZURE_CONFIG_DIR"]="/tmp/diagnostic/wordle-blob-apply-123"
            with self.assertRaises(ValueError):d.credential("PLAN",self.j)

    def test_wrong_ref_sha_and_rerun_rejected(self):
        for key,value in (("GITHUB_REF","refs/heads/main"),("GITHUB_SHA","b"*40),("GITHUB_RUN_ATTEMPT","2")):
            with patch.dict(os.environ,dict(self.env(),**{key:value}),clear=True),self.assertRaises(ValueError):d.config()

    def test_wait_and_finish_reuse_existing_protocol(self):
        for stage,target in (("wait-open","wait_open"),("finish","finish")):
            with patch("sys.argv",["diagnostic",stage]),patch.object(d.flow,target) as method:self.assertEqual(d.main(),0);method.assert_called_once()

    def test_out_of_sequence_and_unverified_opening_stop_before_token(self):
        env=self.env()
        for opened,completed in ((False,[]),(True,[])):
            j=dict(self.j,opening_verified=opened,ip="1.1.1.1",completed=completed)
            with patch.dict(os.environ,env,clear=True):j["inputs_sha256"]=d.digest(d.canonical(d.config()))
            with patch.dict(os.environ,env,clear=True),patch.object(d.flow,"journal_for_run",return_value=j),patch.object(d,"outward_ip",return_value="1.1.1.1"),patch.object(d,"credential") as token,self.assertRaises(ValueError):d.run_block("APPLY")
            token.assert_not_called()

    def test_failure_does_not_expose_raw_details(self):
        out=io.StringIO()
        with patch("sys.argv",["diagnostic","apply"]),patch.object(d,"run_block",side_effect=RuntimeError("private-token")),patch("sys.stderr",out):self.assertEqual(d.main(),1)
        self.assertNotIn("private-token",out.getvalue())

    def test_workflow_manual_protected_no_terraform_or_arbitrary_targets(self):
        source=(Path(__file__).resolve().parents[1]/d.WORKFLOW).read_text();w=yaml.load(source,Loader=yaml.BaseLoader)
        self.assertEqual(set(w["on"]),{"workflow_dispatch"});self.assertEqual(set(w["on"]["workflow_dispatch"]["inputs"]),{"approved_sha","ci_run","confirmation_issue"})
        j=w["jobs"]["diagnostic"];self.assertEqual(j["environment"],"wordle-azure-demo");self.assertEqual(j["runs-on"],"ubuntu-24.04")
        self.assertEqual(w["concurrency"]["group"],"wordle-storage-firewall-supervised")
        self.assertNotIn("setup-terraform",source);self.assertNotIn("WORDLE_PLAN_ENABLED",source);self.assertNotIn("WORDLE_APPLY_ENABLED",source)
        self.assertEqual(len([s for s in j["steps"] if s.get("uses")=="azure/login@v2"]),3)
        for forbidden in ("flow.ops.run(", "flow.ops.prepare(", "flow.execute_plan(", "subprocess."):
            self.assertNotIn(forbidden,Path(d.__file__).read_text())

if __name__ == "__main__":unittest.main()
