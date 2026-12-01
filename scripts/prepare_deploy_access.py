"""Render administrative namespace/RBAC bootstrap locally; never apply it implicitly."""
import argparse
import json
from pathlib import Path
import subprocess
import uuid
import yaml
from azure_supervised import ROOT, external


def access(principal, objects):
    if str(uuid.UUID(principal)) != principal: raise ValueError("Exact Entra principal UUID required")
    docs=[o for o in objects if o and o['kind'] in {'Namespace','ClusterRole','ClusterRoleBinding','Role','RoleBinding','IngressClass'}]
    if {o['metadata']['name'] for o in docs if o['kind']=='Namespace'} != {'wordle-demo','wordle-observability'}:
        raise ValueError('Unexpected namespace graph')
    subject={'kind':'User','name':principal,'apiGroup':'rbac.authorization.k8s.io'}
    verbs=['get','list','watch','create','update','patch','delete']
    for ns in ('wordle-demo','wordle-observability'):
        docs += [dict(apiVersion='rbac.authorization.k8s.io/v1',kind='Role',metadata={'name':'wordle-hosted-deploy','namespace':ns},rules=[
            {'apiGroups':[''],'resources':['pods','services','secrets','configmaps','serviceaccounts','persistentvolumeclaims','events'],'verbs':verbs},
            {'apiGroups':[''],'resources':['pods/exec','pods/portforward'],'verbs':['create']},
            {'apiGroups':[''],'resources':['pods/log'],'verbs':['get']},
            {'apiGroups':['apps'],'resources':['deployments','statefulsets','daemonsets','replicasets','deployments/scale','statefulsets/scale'],'verbs':verbs},
            {'apiGroups':['networking.k8s.io'],'resources':['ingresses','networkpolicies'],'verbs':verbs},
            {'apiGroups':['policy'],'resources':['poddisruptionbudgets'],'verbs':verbs},
            {'apiGroups':['discovery.k8s.io'],'resources':['endpointslices'],'verbs':['get','list','watch']}
        ]),dict(apiVersion='rbac.authorization.k8s.io/v1',kind='RoleBinding',metadata={'name':'wordle-hosted-deploy','namespace':ns},
                 roleRef={'apiGroup':'rbac.authorization.k8s.io','kind':'Role','name':'wordle-hosted-deploy'},subjects=[subject])]
    docs += [dict(apiVersion='rbac.authorization.k8s.io/v1',kind='ClusterRole',metadata={'name':'wordle-hosted-deploy-read'},rules=[
        {'apiGroups':[''],'resources':['nodes'],'verbs':['get','list','watch']},
        {'apiGroups':[''],'resources':['namespaces'],'resourceNames':['wordle-demo','wordle-observability'],'verbs':['get']}
    ]),dict(apiVersion='rbac.authorization.k8s.io/v1',kind='ClusterRoleBinding',metadata={'name':'wordle-hosted-deploy-read'},
             roleRef={'apiGroup':'rbac.authorization.k8s.io','kind':'ClusterRole','name':'wordle-hosted-deploy-read'},subjects=[subject])]
    return {'apiVersion':'v1','kind':'List','items':docs}


def main():
    p=argparse.ArgumentParser();p.add_argument('--principal-id',required=True);p.add_argument('--approved-sha',required=True);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    if sha!=a.approved_sha:raise ValueError('Administrative manifests must match the approved source')
    rendered=subprocess.check_output(['kubectl','kustomize',str(ROOT/'k8s/aks-full')],timeout=60)
    result=access(a.principal_id,list(yaml.safe_load_all(rendered)));output=external(a.output)
    with output.open('x',encoding='utf-8') as f:json.dump(result,f,indent=2)
    print('Administrative manifest prepared locally; no Kubernetes or Azure modification performed')

if __name__=='__main__':main()
