"""Hosted deployment guards: synthetic fixtures and mocked remote boundaries only."""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch, MagicMock
import yaml
import cd_deploy_workflow as d
import prepare_deploy_access as access
from cd_plan_contract import canonical, ContractError


class HostedTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.values={'subscription_id':'22222222-2222-4222-8222-222222222222','tenant_id':'33333333-3333-4333-8333-333333333333',
            'resource_group_name':'rg-wordle-academic','node_resource_group_name':'rg-wordle-academic-nodes','cluster_name':'aks-wordle-academic',
            'admin_group_object_ids':['11111111-1111-4111-8111-111111111111'],'api_authorized_cidrs':['8.8.8.8/32'],'api_access_approved':True}
        self.env={'PATH':os.environ.get('PATH',''),'GITHUB_REPOSITORY':'lromerob/wordle','GITHUB_REF':d.flow.BRANCH,'GITHUB_ACTOR':'lromerob','GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_RUN_ATTEMPT':'1',
            'GITHUB_WORKFLOW_REF':'lromerob/wordle/'+d.WORKFLOW+'@'+d.flow.BRANCH,'WORDLE_DEPLOY_ENABLED':'true','APPROVED_SHA':'a'*40,'GITHUB_SHA':'a'*40,'CI_RUN':'100','GITHUB_RUN_ID':'200','CONFIRMATION_ISSUE':'7',
            'ARM_CLIENT_ID':'44444444-4444-4444-8444-444444444444','DEPLOY_CLIENT_ID':'44444444-4444-4444-8444-444444444444','DEPLOY_PRINCIPAL_ID':'55555555-5555-4555-8555-555555555555',
            'PLAN_CLIENT_ID':'66666666-6666-4666-8666-666666666666','APPLY_CLIENT_ID':'77777777-7777-4777-8777-777777777777','DIAGNOSTIC_CLIENT_ID':'88888888-8888-4888-8888-888888888888',
            'ARM_TENANT_ID':self.values['tenant_id'],'ARM_SUBSCRIPTION_ID':self.values['subscription_id'],'DEPLOY_ACKNOWLEDGED':'true',
            'PLAN_VARIABLES_JSON':canonical(self.values).decode(),'BACKEND_DIGEST':'sha256:'+'b'*64,'FRONTEND_DIGEST':'sha256:'+'c'*64,
            'WORDLE_DEMO_ADMIN_PASSWORD':'synthetic-admin-'+'a'*32,'WORDLE_DEMO_APP_PASSWORD':'synthetic-app-'+'b'*32,'WORDLE_GRAFANA_DEMO_PASSWORD':'synthetic-grafana-'+'c'*32,
            'GITHUB_ACTIONS':'true','ARM_USE_OIDC':'true','ARM_USE_AZUREAD':'true','ARM_USE_CLI':'false','WORDLE_APPROVED_CLIENT_ID':'44444444-4444-4444-8444-444444444444',
            'ACTIONS_ID_TOKEN_REQUEST_URL':'https://pipelines.actions.githubusercontent.com/token','ACTIONS_ID_TOKEN_REQUEST_TOKEN':'synthetic','RUNNER_TEMP':str(self.root)}
        p=patch.dict(os.environ,self.env,clear=True);p.start();self.addCleanup(p.stop)
        guard=patch.object(socket.socket,'connect',side_effect=AssertionError('Network forbidden'));guard.start();self.addCleanup(guard.stop)
        self.c={'id':'/subscriptions/'+self.values['subscription_id']+'/resourceGroups/rg-wordle-academic/providers/Microsoft.ContainerService/managedClusters/aks-wordle-academic',
            'tags':{'project':'wordle'},'provisioningState':'Succeeded','disableLocalAccounts':True,'aadProfile':{'managed':True,'enableAzureRbac':False},
            'kubernetesVersion':'1.35.9','apiServerAccessProfile':{'authorizedIpRanges':['8.8.8.8/32'],'enablePrivateCluster':False}}

    def test_valid_config_and_reject_wrong_context_identity_secrets(self):
        self.assertEqual(d.config(),self.values)
        for key,value in [('GITHUB_SHA','d'*40),('WORDLE_DEPLOY_ENABLED','false'),('GITHUB_RUN_ATTEMPT','2'),('DEPLOY_ACKNOWLEDGED','false'),
                          ('ARM_CLIENT_ID',self.env['APPLY_CLIENT_ID']),('BACKEND_DIGEST','latest'),('WORDLE_DEMO_APP_PASSWORD','short')]:
            with self.subTest(key=key),patch.dict(os.environ,{key:value}),self.assertRaises((ContractError,ValueError)):d.config()

    def test_ci_and_protection_fail_before_login(self):
        with patch.object(d,'ci_evidence',side_effect=ValueError('bad CI')),self.assertRaises(ValueError):d.check()
        api=MagicMock();api.environment.return_value={'can_admins_bypass':True}
        with patch.object(d,'ci_evidence'),patch.object(d,'GitHubReadAdapter',return_value=api),self.assertRaises(ContractError):d.check()

    def test_cluster_rejects_mismatch_and_access_error(self):
        with patch.object(d.ops,'az',return_value=self.c):self.assertEqual(d.cluster(self.values),self.c)
        for key,value in [('id','wrong'),('disableLocalAccounts',False),('provisioningState','Updating'),('aadProfile',{'managed':True,'enableAzureRbac':True})]:
            c=deepcopy(self.c);c[key]=value
            with patch.object(d.ops,'az',return_value=c),self.assertRaises(ContractError):d.cluster(self.values)
        with patch.object(d.ops,'az',side_effect=RuntimeError('Forbidden')),self.assertRaises(RuntimeError):d.cluster(self.values)

    def test_api_boundary_only_exact_union_and_no_storage_operations(self):
        base=d.boundary(self.c);opened=d.opened(base,'1.1.1.1')
        self.assertEqual(base['authorizedIpRanges'],['8.8.8.8/32']);self.assertEqual(opened['authorizedIpRanges'],['1.1.1.1/32','8.8.8.8/32'])
        for cidr in ['0.0.0.0/0','8.8.8.0/24','127.0.0.1/32']:
            c=deepcopy(self.c);c['apiServerAccessProfile']['authorizedIpRanges']=[cidr]
            with self.assertRaises((ContractError,ValueError)):d.boundary(c)
        with self.assertRaises(ContractError):d.opened(base,'8.8.8.8')

    def prepared(self):
        account={'user':{'type':'servicePrincipal','name':self.env['DEPLOY_CLIENT_ID']}}
        with patch.object(d.ops,'authenticate'),patch.object(d.ops,'az',return_value=account),patch.object(d,'cluster',return_value=self.c),patch.object(d,'tools'),patch.object(d,'outward_ip',return_value='1.1.1.1'),patch.object(d,'summary'):
            d.prepare()
        return d.journal()

    def comment(self,j):
        return {'body':j['phrase'],'user':{'id':69647965,'login':'lromerob','type':'User'},'author_association':'OWNER',
            'issue_url':'https://api.github.com/repos/lromerob/wordle/issues/7','created_at':j['started'],'updated_at':j['started']}

    def test_prepare_wait_exact_owner_comment_and_arm_union(self):
        j=self.prepared();api=MagicMock();api.comments.return_value=[self.comment(j)];c=deepcopy(self.c);c['apiServerAccessProfile']=d.opened(j['baseline'],j['ip'])
        with patch.object(d,'GitHubReadAdapter',return_value=api),patch.object(d,'cluster',return_value=c),patch.object(d,'outward_ip',return_value=j['ip']):d.wait_open()
        self.assertTrue(d.journal()['opening_verified'])

    def test_wrong_arm_union_or_duplicate_confirmation_rejected(self):
        j=self.prepared();api=MagicMock();api.comments.return_value=[self.comment(j)]
        with patch.object(d,'GitHubReadAdapter',return_value=api),patch.object(d,'cluster',return_value=self.c),patch.object(d,'outward_ip',return_value=j['ip']),self.assertRaises(ContractError):d.wait_open()
        api.comments.return_value=[self.comment(j)]*2
        with patch.object(d,'GitHubReadAdapter',return_value=api),self.assertRaises(ContractError):d.wait_open()

    def test_wait_timeout_cannot_mark_open(self):
        self.prepared();api=MagicMock();api.comments.return_value=[]
        with patch.object(d,'GitHubReadAdapter',return_value=api),patch.object(d.time,'monotonic',side_effect=[0,601]),self.assertRaises(ValueError):d.wait_open()
        self.assertNotIn('opening_verified',d.journal())

    def test_finish_verifies_restoration_and_removes_credentials(self):
        self.prepared();(d.workdir()/'aks.kubeconfig').write_text('synthetic')
        with patch.object(d,'cluster',return_value=self.c),patch.object(d,'summary'):d.finish()
        self.assertFalse((d.workdir()/'variables.json').exists());self.assertFalse((d.workdir()/'aks.kubeconfig').exists())

    def test_finish_timeout_never_claims_security_restored(self):
        j=self.prepared();c=deepcopy(self.c);c['apiServerAccessProfile']=d.opened(j['baseline'],j['ip'])
        with patch.object(d,'cluster',return_value=c),patch.object(d,'summary'),patch.object(d.time,'monotonic',side_effect=[0,601]),self.assertRaises(ValueError):d.finish()
        self.assertFalse((d.workdir()/'variables.json').exists())

    def test_release_exact_revision_and_real_kustomize_without_checkout_changes(self):
        def command(args):
            return subprocess.CompletedProcess(args,0,subprocess.check_output([shutil.which('kubectl') or 'kubectl',*map(str,args[1:])]),b'')
        with patch.object(d,'registry',return_value={'revision':'a'*40}),patch.object(d.app,'command',side_effect=command):
            profile,rendered,refs=d.release(self.root)
        objects=decode_local(rendered)['items'];self.assertTrue(all(o['kind'] not in d.ADMIN_KINDS for o in objects))
        self.assertEqual(json.loads((profile/'images.lock.json').read_text())['source_commit'],'a'*40)
        self.assertIn(self.env['BACKEND_DIGEST'],rendered.decode());self.assertIn(self.env['FRONTEND_DIGEST'],rendered.decode())
        self.assertTrue(all(o['metadata']['namespace'] in d.NAMESPACES for o in objects))
        with patch.object(d,'registry',return_value={'revision':'f'*40}),self.assertRaises(ContractError):d.release(self.root/'reject')

    def test_administrative_access_scoped_no_cluster_admin_or_runner_rbac_write(self):
        objects=[{'kind':'Namespace','metadata':{'name':ns}} for ns in d.NAMESPACES]
        docs=access.access(self.env['DEPLOY_PRINCIPAL_ID'],objects)['items']
        roles=[o for o in docs if o['kind']=='Role'];self.assertEqual(len(roles),2)
        for role in roles:
            self.assertIn(role['metadata']['namespace'],d.NAMESPACES)
            self.assertTrue(all('*' not in r['resources'] and '*' not in r['verbs'] and 'rbac.authorization.k8s.io' not in r['apiGroups'] for r in role['rules']))
        self.assertNotIn('cluster-admin',json.dumps(docs))
        for o in docs:
            if o['kind']=='ClusterRole':self.assertTrue(all(set(r['verbs']) <= {'get','list','watch'} for r in o['rules']))

    def test_tools_reject_wrong_version_or_unavailable(self):
        def command(args):return subprocess.CompletedProcess(args,0,b'{"clientVersion":{"gitVersion":"v1.35.3"}}' if args[0]=='kubectl' else b'v0.2.22',b'')
        with patch.object(d.app,'command',side_effect=command),patch.object(d.ops,'az',return_value={'azure-cli':'2.86.0'}):d.tools(self.c)
        with patch.object(d.app,'command',side_effect=FileNotFoundError()),self.assertRaises(FileNotFoundError):d.tools(self.c)
        c=deepcopy(self.c);c['kubernetesVersion']='1.32.0'
        with patch.object(d.app,'command',side_effect=command),self.assertRaises(ContractError):d.tools(c)

    def test_workflow_manual_disabled_separate_identity_and_finish(self):
        w=yaml.load((d.ops.ROOT/d.WORKFLOW).read_text(encoding='utf-8-sig'),Loader=yaml.BaseLoader)
        self.assertEqual(set(w['on']),{'workflow_dispatch'});job=w['jobs']['hosted-deploy'];self.assertEqual(job['runs-on'],'ubuntu-24.04')
        self.assertIn('WORDLE_DEPLOY_ENABLED',job['if']);self.assertEqual(job['environment'],'wordle-azure-demo')
        self.assertEqual(job['env']['ARM_CLIENT_ID'],'${{ vars.WORDLE_DEPLOY_CLIENT_ID }}')
        self.assertTrue(any(s.get('if')=='${{ always() }}' and s.get('run','').endswith(' finish') for s in job['steps']))
        self.assertNotIn('terraform',json.dumps(w).lower());self.assertNotIn('self-hosted',json.dumps(w))

    def test_deploy_requires_verified_opening_before_any_mutation(self):
        self.prepared()
        with patch.object(d.app,'command') as cmd,self.assertRaises(ContractError):d.deploy()
        cmd.assert_not_called()

    def test_deploy_orchestrates_existing_acceptance_and_closes_on_failure(self):
        j=self.prepared();j["opening_verified"]=True;(d.workdir()/"api.json").write_bytes(canonical(j))
        cinfo=deepcopy(self.c);cinfo["apiServerAccessProfile"]=d.opened(j["baseline"],j["ip"])
        cluster=MagicMock();cluster.prefix=["kubectl","--kubeconfig","synthetic"]
        def call(*args):
            if args[:2]==("auth","whoami"): return canonical({"status":{"userInfo":{"username":self.env["DEPLOY_PRINCIPAL_ID"]}}})
            if args[:2]==("get","nodes"):return canonical({"items":[{"status":{"conditions":[{"type":"Ready","status":"True"}]}}]})
            if args[:2]==("get","namespace"):
                return canonical({"metadata":{"labels":{"wordle.environment":"private-postgres-demo" if args[2]=="wordle-demo" else "private-observability-demo"}}})
            return canonical({"items":[]})
        cluster.call.side_effect=call;session=MagicMock();session.exercise.side_effect=RuntimeError("controlled acceptance failure")
        with patch.object(d,"cluster",return_value=cinfo),patch.object(d,"outward_ip",return_value=j["ip"]),patch.object(d,"release",return_value=(self.root,b"{}",{})),patch.object(d.app,"command") as cmd,patch.object(d.app,"Cluster",return_value=cluster),patch.object(d.app,"Session",return_value=session),patch.object(d,"configure"),patch("validation.prepare"),patch.object(d,"close_instructions") as close,self.assertRaises(RuntimeError):
            # get-credentials writes a kubeconfig at the real subprocess boundary.
            def run(args,**kw):
                if args[:3]==["az","aks","get-credentials"]: (d.workdir()/"aks.kubeconfig").write_text("synthetic")
                return subprocess.CompletedProcess(args,0,b"",b"")
            cmd.side_effect=run;d.deploy()
        session.exercise.assert_called_once();session.close.assert_called_once();close.assert_called_once()
        self.assertFalse(any("--admin" in c.args[0] for c in cmd.call_args_list))
        self.assertFalse(any("terraform" in c.args[0] for c in cmd.call_args_list))

    def test_failure_result_survives_session_cleanup_failure(self):
        j=self.prepared();j["opening_verified"]=True;(d.workdir()/"api.json").write_bytes(canonical(j))
        cinfo=deepcopy(self.c);cinfo["apiServerAccessProfile"]=d.opened(j["baseline"],j["ip"])
        cluster=MagicMock();cluster.prefix=["kubectl","--kubeconfig","synthetic"]
        def call(*args):
            if args[:2]==("auth","whoami"): return canonical({"status":{"userInfo":{"username":self.env["DEPLOY_PRINCIPAL_ID"]}}})
            if args[:2]==("get","nodes"):return canonical({"items":[{"status":{"conditions":[{"type":"Ready","status":"True"}]}}]})
            if args[:2]==("get","namespace"):
                return canonical({"metadata":{"labels":{"wordle.environment":"private-postgres-demo" if args[2]=="wordle-demo" else "private-observability-demo"}}})
            return canonical({"items":[]})
        cluster.call.side_effect=call;session=MagicMock()
        original=PermissionError("PRIVATE-DO-NOT-EXPORT")
        def exercise():
            evidence=d.workdir()/"evidence";evidence.mkdir()
            (evidence/"result.json").write_bytes(canonical({"result":"FAIL","error":{"stage":"pod_inventory","operation":"list_demo_namespace_pods","category":"PermissionError"},"observability":{"firing_delivered":True},"cleanup":{"port_forwards_closed":True}}))
            raise original
        session.exercise.side_effect=exercise;session.close.side_effect=OSError("PRIVATE-DO-NOT-EXPORT")
        def command(args,**kw):
            if args[:3]==["az","aks","get-credentials"]:(d.workdir()/"aks.kubeconfig").write_text("synthetic")
            return subprocess.CompletedProcess(args,0,b"",b"")
        with patch.object(d,"cluster",return_value=cinfo),patch.object(d,"outward_ip",return_value=j["ip"]),patch.object(d,"release",return_value=(self.root,b"{}",{})),patch.object(d.app,"command",side_effect=command),patch.object(d.app,"Cluster",return_value=cluster),patch.object(d.app,"Session",return_value=session),patch.object(d,"configure"),patch("validation.prepare"),patch.object(d,"close_instructions") as close,self.assertRaises(PermissionError) as caught:
            d.deploy()
        self.assertIs(caught.exception,original);close.assert_called_once()
        report=json.loads((d.workdir()/"evidence/result.json").read_bytes())
        self.assertEqual(report["result"],"FAIL");self.assertEqual(report["error"]["stage"],"pod_inventory")
        self.assertTrue(report["observability"]["firing_delivered"])
        self.assertEqual(report["cleanup"]["errors"][0]["operation"],"close_session")
        self.assertFalse(report["cleanup"]["close_session"])
        self.assertTrue(report["cleanup"]["request_api_closure"])
        self.assertNotIn("PRIVATE-DO-NOT-EXPORT",json.dumps(report))

    def test_prepared_observability_namespace_checked_before_secret(self):
        from validation import prepare
        bad=subprocess.CompletedProcess([],0,b'{"metadata":{"labels":{}}}',b'')
        command=MagicMock(return_value=bad)
        with self.assertRaises(ValueError):prepare(command,["kubectl"],namespace_exists=True)
        self.assertEqual(command.call_count,1)

    def test_observability_bootstrap_default_and_precreated_paths(self):
        from validation import prepare
        labels={"wordle.environment":"private-observability-demo","pod-security.kubernetes.io/enforce":"privileged"}
        def command(args,**kw):return subprocess.CompletedProcess(args,0,canonical({"metadata":{"labels":labels}}),b"")
        for existing in (False,True):
            mock=MagicMock(side_effect=command)
            result=prepare(mock,["kubectl"],namespace_exists=existing)
            self.assertEqual(result,self.env["WORDLE_GRAFANA_DEMO_PASSWORD"])
            self.assertEqual(mock.call_count,2)
            if existing:self.assertEqual(mock.call_args_list[0].args[0][1:3],["get","namespace"])
            else:self.assertEqual(json.loads(mock.call_args_list[0].kwargs["data"])["kind"],"Namespace")
            self.assertEqual(json.loads(mock.call_args_list[-1].kwargs["data"])["kind"],"Secret")

    def test_session_uses_external_current_release_lock(self):
        refs=["ghcr.io/lromerob/wordle-"+c+"@sha256:"+x*64 for c,x in (("backend","b"),("frontend","c"))]
        lock=self.root/"images.lock.json";lock.write_bytes(canonical({"source_commit":"a"*40,"images":dict(zip((r.split('@')[0] for r in refs),refs))}))
        cluster=MagicMock()
        pods=[{"metadata":{},"spec":{"containers":[{"name":"app","image":ref}]},"status":{"containerStatuses":[{"name":"app","ready":True,"imageID":ref}]}} for ref in refs]
        cluster.call.side_effect=[canonical({"items":pods}),canonical({"items":[]})]
        session=d.app.Session(cluster,self.root/"evidence",lock)
        with patch.object(d.app,"inspect_registry",side_effect=lambda ref:{"revision":"a"*40,"runtime_digests":[ref.split('@')[1]]}):session.verify_images()
        self.assertEqual(json.loads((self.root/"evidence/images.json").read_text())["source_commit"],"a"*40)

    def test_cli_failure_sanitized_and_finish_still_dispatchable(self):
        out=io.StringIO()
        with patch.object(d,'deploy',side_effect=RuntimeError('secret-not-for-logs')),patch.object(sys_argv(),'argv',['deploy','deploy']),patch('sys.stderr',out):self.assertEqual(d.main(),1)
        self.assertNotIn('secret-not-for-logs',out.getvalue())


def decode_local(raw):return json.loads(raw)
def sys_argv():
    import sys
    return sys

if __name__=='__main__':unittest.main()
