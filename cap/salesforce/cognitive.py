from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch

from ..cognitive_graph_reference import Config, QueenOfGanglia
from .graph import SalesforceGraphStore

CHECKPOINT=Path(__file__).with_name('queen_salesforce_seed314.pt')


def _domain(object_name:str)->int:
    name=object_name.lower()
    if name in {'account','contact','lead','campaign','campaignmember'}: return 0
    if name in {'opportunity','quote','contract','order','orderitem','product2','pricebookentry'}: return 1
    if any(x in name for x in ('invoice','payment','credit','billing')) or name in {'asset'}: return 2
    return 3


def _normalize_adj(a:np.ndarray)->np.ndarray:
    a=np.maximum(a,a.T); np.fill_diagonal(a,1.0); d=a.sum(-1); inv=1.0/np.sqrt(np.maximum(d,1e-6)); return (inv[:,None]*a*inv[None,:]).astype(np.float32)


@dataclass(frozen=True)
class QueenResult:
    ranked_nodes:list[dict[str,Any]]
    action_probabilities:dict[str,float]
    selected_nodes:list[str]
    model_provenance:dict[str,Any]


class SalesforceQueenService:
    """Runs the Graph Cognitive Fabric Queen over a bounded Salesforce record subgraph.

    The included weights were trained on the synthetic Graph Cognitive Fabric v0.1
    benchmark. They make the product path executable, but are not claimed to be
    calibrated for any customer's Salesforce org. Org-specific calibration should
    produce a versioned checkpoint before production use.
    """
    ACTIONS=('remediate','hold','human_review')
    def __init__(self,checkpoint:Path=CHECKPOINT):
        cfg=Config(nodes=16,steps=7,feat_dim=10,hidden=32,packet_dim=16)
        self.cfg=cfg; self.model=QueenOfGanglia(cfg,use_graph=True)
        self.model.load_state_dict(torch.load(checkpoint,map_location='cpu',weights_only=True)); self.model.eval()

    def _select_nodes(self,store:SalesforceGraphStore,target:str|None)->list[str]:
        nodes=[]
        if target:
            nodes=[x['node']['node_id'] for x in store.impact_radius(target,max_depth=5)]
        for change in store.recent_changes(200):
            nid=store.node_id(change['object_name'],change['record_id'])
            if nid not in nodes: nodes.append(nid)
        for node in store.list_nodes(limit=200):
            if node.node_id not in nodes: nodes.append(node.node_id)
        return nodes[:self.cfg.nodes]

    def analyze(self,store:SalesforceGraphStore,*,target_node_id:str|None=None)->QueenResult:
        selected=self._select_nodes(store,target_node_id)
        n=self.cfg.nodes; t=self.cfg.steps
        while len(selected)<n: selected.append(f'pad:{len(selected)}')
        index={nid:i for i,nid in enumerate(selected)}
        x=np.zeros((1,t,n,10),np.float32); adj=np.zeros((1,t,n,n),np.float32); node_type=np.zeros((1,n),np.int64)
        real=set(store.list_node_ids())
        for i,nid in enumerate(selected):
            if nid not in real:
                x[0,:,i,3]=1.0; continue
            node=store.node(nid); typ=_domain(node.object_name); node_type[0,i]=typ
            x[0,:,i,5]=0.90 if node.object_name.endswith('__c') else 1.0
            x[0,:,i,6+typ]=1.0
        base=np.zeros((n,n),np.float32)
        for edge in store.list_edges():
            if edge.source in index and edge.target in index:
                base[index[edge.source],index[edge.target]]=1.0; base[index[edge.target],index[edge.source]]=1.0
        norm=_normalize_adj(base)
        for step in range(t): adj[0,step]=norm
        changes=store.recent_changes(500)
        # Oldest-to-newest temporal bins. A change signal is intentionally derived
        # only from observable changed-field density and event type.
        ordered=list(reversed(changes))
        for pos,ch in enumerate(ordered):
            nid=store.node_id(ch['object_name'],ch['record_id'])
            if nid not in index: continue
            i=index[nid]; step=min(t-1,int(pos/max(1,len(ordered))*t))
            density=min(1.0,len(ch['changed_fields'])/6.0)
            sign=-1.0 if ch['change_type']=='DELETE' else 1.0
            x[0,step:,i,0]+=sign*(0.35+0.65*density)
            x[0,step:,i,2]=1.0
            x[0,step:,i,4]=max(0.0,1.0-step/(t-1))
        x[0,1:,:,1]=x[0,1:,:,0]-x[0,:-1,:,0]
        x[:,:,:,0]=np.clip(x[:,:,:,0],-1,1)
        with torch.no_grad():
            roots,actions=self.model(torch.tensor(x),torch.tensor(adj),torch.tensor(node_type))
            probs=torch.softmax(roots[0,-1],-1).numpy(); act=torch.softmax(actions[0,-1],-1).numpy()
        ranked=[]
        for i in np.argsort(-probs):
            nid=selected[int(i)]
            if nid.startswith('pad:'): continue
            node=store.node(nid)
            ranked.append({'node_id':nid,'object_name':node.object_name,'record_id':node.record_id,'queen_probability':float(probs[i])})
        return QueenResult(ranked,{name:float(act[i]) for i,name in enumerate(self.ACTIONS)},[x for x in selected if not x.startswith('pad:')],{'checkpoint':CHECKPOINT.name,'training_domain':'synthetic Graph Cognitive Fabric v0.1','production_calibrated':False,'nodes':len([x for x in selected if not x.startswith('pad:')])})
