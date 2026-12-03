"""Focused regressions for namespaced acceptance and sanitised failure evidence."""
import io
import itertools
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.parse
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"k8s/observability"))
import validation as v

PRIVATE = "PRIVATE-DO-NOT-EXPORT"

class Response:
    def __init__(self, value):
        self.status=200
        self.headers=SimpleNamespace(get_content_type=lambda:"application/json")
        self.value=value
    def read(self): return json.dumps(self.value).encode()
    def __enter__(self): return self
    def __exit__(self,*args): pass

class AcceptanceDiagnosticsTests(unittest.TestCase):
    def test_namespace_queries_combine_pods_without_global_access(self):
        calls=[]
        def command(args):
            calls.append(args)
            ns=args[args.index("-n")+1]
            return SimpleNamespace(stdout=json.dumps({"items":[{"metadata":{"namespace":ns}}]}).encode())
        pods=v.demo_pods(command,["kubectl","--context","synthetic"])
        self.assertEqual([p["metadata"]["namespace"] for p in pods],["wordle-demo","wordle-observability"])
        self.assertEqual(len(calls),2)
        self.assertFalse(any("-A" in c or "--all-namespaces" in c for c in calls))

    def exercise(self, mode=None, cleanup_failure=False):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);root=Path(tmp.name)
        records=[];commands=[];queries=[];processes=[];event_calls=0
        def command(args):
            commands.append(args)
            if "pods" in args:
                if mode=="pods": raise PermissionError(PRIVATE)
                ns=args[args.index("-n")+1]
                pod={"metadata":{"namespace":ns,"name":"synthetic"},"spec":{"containers":[{"name":"demo"}]},"status":{"containerStatuses":[]}}
                if mode=="resources":pod["status"]["containerStatuses"]=[{"lastState":{"terminated":{"reason":"OOMKilled"}}}]
                return SimpleNamespace(stdout=json.dumps({"items":[pod]}).encode())
            if "nodes" in args:return SimpleNamespace(stdout=b'{"items":[{"metadata":{"name":"synthetic"},"status":{"allocatable":{}}}]}')
            raise AssertionError("Unexpected command")
        def query(sql):
            queries.append(sql)
            if sql.startswith("GRANT") and mode in ("restore","primary_and_restore"):raise PermissionError(PRIVATE)
            return "100"
        def popen(*args,**kw):
            p=MagicMock();p.poll.return_value=None
            if cleanup_failure:p.terminate.side_effect=OSError(PRIVATE)
            processes.append(p);return p
        def http(req,timeout=None):
            nonlocal event_calls
            u=urllib.parse.urlsplit(req.full_url);path=u.path
            query_args=urllib.parse.parse_qs(u.query)
            series=[{"value":[0,"1"]}]
            if path=="/api/v1/query" or "/proxy/uid/prometheus/" in path:value={"status":"success","data":{"result":series}}
            elif path=="/api/v1/targets":value={"data":{"activeTargets":[{"labels":{"job":"wordle","instance":"synthetic"},"health":"up"}]}}
            elif path.endswith("/query_range"):
                expr=query_args.get("query",[""])[0]
                if "wordle-deploy" in expr:items=[{"event":"automatic_rollback_verified"}]
                elif "wordle-frontend" in expr:items=[{"status":503}]
                else:items=[{"route":"/game/intento","status":200,"trace_id":"synthetic"},{"status":500,"trace_id":"synthetic-error"}]
                value={"status":"success","data":{"result":[{"values":[[0,json.dumps(x)] for x in items]}]}}
            elif path.startswith("/api/traces/"):value={"operation":"POST /game/intento"}
            elif path=="/api/dashboards/uid/wordle-demo":value={"dashboard":{"panels":[{}]*8}}
            elif path=="/api/datasources":value=[{"uid":x} for x in ["prometheus","loki","tempo"]]
            elif path=="/api/v2/alerts":value=[]
            elif path=="/events":
                event_calls+=1
                value=[{"time":time.time()+100,"status":state,"alertname":name,"startsAt":name}
                       for name in ["WordleUnavailable","WordleCriticalLog"] for state in ["firing","resolved"]]
                if event_calls==1 or (mode=="resolved" and event_calls>2):value=[]
            elif path=="/game/intento":
                if mode=="primary_and_restore":raise ValueError(PRIVATE)
                response=Response({"error":"synthetic"});response.status=500;return response
            elif path=="/game/synthetic":
                if mode=="recovery":raise urllib.error.URLError(PRIVATE)
                value={"partida":{"estado":"ganada"}}
            else:raise AssertionError("Unexpected HTTP fixture path")
            return Response(value)
        ticks=itertools.count(0,10);opener=SimpleNamespace(open=http);caught=None
        with patch.object(v.subprocess,"Popen",side_effect=popen),patch.object(v.socket,"create_connection",return_value=MagicMock()),patch.object(v.urllib.request,"build_opener",return_value=opener),patch.object(v.time,"sleep"),patch.object(v.time,"monotonic",side_effect=lambda:next(ticks)):
            try:v.validate(command,["kubectl"],query,lambda:"unchanged","synthetic","x"*64,root,lambda name,**fields:records.append(dict(event=name,**fields)),disk_reader=lambda:{"scope":"PVC"})
            except BaseException as error:caught=error
        report=json.loads((root/"result.json").read_text())
        self.assertNotIn(PRIVATE,json.dumps(report)+json.dumps(records))
        self.assertTrue(all(p.terminate.called for p in processes))
        return report,caught,commands,queries

    def test_success_and_resource_inventory_in_both_namespaces(self):
        report,error,commands,queries=self.exercise()
        self.assertIsNone(error);self.assertEqual(report["result"],"PASS")
        self.assertTrue(report["observability"]["resource_checks_pass"])
        self.assertTrue(report["cleanup"]["select_restored"])
        self.assertEqual([c[c.index("-n")+1] for c in commands if "pods" in c],["wordle-demo","wordle-observability"])

    def test_post_firing_fault_boundaries_have_partial_result_and_cleanup(self):
        for mode,stage in [("restore","restore_select"),("resolved","resolved_notifications"),("recovery","http_sql_recovery"),("pods","pod_inventory"),("resources","resource_checks")]:
            with self.subTest(mode=mode):
                report,error,_,queries=self.exercise(mode)
                self.assertIsNotNone(error);self.assertEqual(report["result"],"FAIL")
                self.assertEqual(report["error"]["stage"],stage)
                self.assertTrue(report["observability"]["firing_delivered"])
                self.assertTrue(report["cleanup"]["port_forwards_closed"])
                self.assertTrue(any(x.startswith("GRANT SELECT") for x in queries))

    def test_original_error_survives_select_restore_and_forward_cleanup_failures(self):
        report,error,_,_=self.exercise("primary_and_restore",cleanup_failure=True)
        self.assertIsInstance(error,ValueError)
        self.assertEqual(report["error"]["category"],"ValueError")
        self.assertFalse(report["cleanup"]["select_restored"])
        self.assertFalse(report["cleanup"]["port_forwards_closed"])
        self.assertTrue(report["cleanup"]["errors"])

if __name__=="__main__":unittest.main()
