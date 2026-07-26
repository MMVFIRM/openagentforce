#!/usr/bin/env python3
"""Graph Cognitive Fabric v0.1.

A discriminating dynamic-enterprise-graph benchmark comparing flat, temporal,
standard GNN, and locally-owned Queen-of-Ganglia models under matched
information.  The hidden incident origin is not exposed in any node feature.
Symptoms are graph-diffused, partially observed, and corrupted by changing
node reliability and copied-error regimes.
"""
from __future__ import annotations

import argparse
import copy
import csv
import json
import math
import random
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

import numpy as np
import torch
from torch import Tensor, nn
import torch.nn.functional as F
from sklearn.tree import DecisionTreeClassifier

HERE = Path(__file__).resolve().parent
NUM_TYPES = 4
NUM_ACTIONS = 3


def seed_all(seed: int) -> None:
    random.seed(seed); np.random.seed(seed); torch.manual_seed(seed)
    torch.set_num_threads(1)


@dataclass
class Config:
    nodes: int = 16
    steps: int = 7
    feat_dim: int = 10
    hidden: int = 32
    packet_dim: int = 16
    train_streams: int = 300
    val_streams: int = 60
    test_streams: int = 100
    epochs: int = 12
    batch: int = 30
    lr: float = 2.5e-3
    weight_decay: float = 1e-4
    root_loss_weight: float = 1.0
    action_loss_weight: float = 0.6


@dataclass
class GraphData:
    x: np.ndarray          # [B,T,N,F]
    adj: np.ndarray        # [B,T,N,N]
    root: np.ndarray       # [B,T]
    action: np.ndarray     # [B,T]
    node_type: np.ndarray  # [B,N]
    regime: np.ndarray     # [B,T]


def _normalize_adj(a: np.ndarray) -> np.ndarray:
    a = a.astype(np.float32)
    a = np.maximum(a, a.T)
    np.fill_diagonal(a, 1.0)
    deg = a.sum(-1)
    inv = 1.0 / np.sqrt(np.maximum(deg, 1e-6))
    return (inv[:, None] * a * inv[None, :]).astype(np.float32)


def _make_graph(rng: np.random.Generator, n: int) -> Tuple[np.ndarray, np.ndarray]:
    # Four enterprise domains; permutation prevents stable node-position tricks.
    types = np.repeat(np.arange(NUM_TYPES), math.ceil(n / NUM_TYPES))[:n]
    rng.shuffle(types)
    a = np.zeros((n, n), np.float32)
    # Connected random backbone.
    order = rng.permutation(n)
    for i in range(1, n):
        j = int(rng.integers(max(0, i - 4), i))
        a[order[i], order[j]] = a[order[j], order[i]] = 1.0
    # Prefer cross-domain dependencies with a few within-domain links.
    for i in range(n):
        for j in range(i + 1, n):
            p = 0.17 if types[i] != types[j] else 0.07
            if rng.random() < p:
                a[i, j] = a[j, i] = 1.0
    return a, types.astype(np.int64)


def _graph_filter(a_norm: np.ndarray) -> np.ndarray:
    n = len(a_norm); eye = np.eye(n, dtype=np.float32)
    a2 = a_norm @ a_norm
    a3 = a2 @ a_norm
    # Root self-signal is intentionally weak; downstream symptoms dominate.
    return 0.10 * eye + 0.95 * a_norm + 0.65 * a2 + 0.30 * a3


def _action_label(root_type: int, severity: float, critical_impact: float, regime: int) -> int:
    # 0=execute remediation, 1=hold, 2=human review. False execution is expensive.
    if severity > 0.68 and root_type in (1, 2) and critical_impact > 0.28:
        return 0
    if critical_impact > 0.48 or regime == 2:
        return 1
    return 2


def generate(seed: int, streams: int, cfg: Config) -> GraphData:
    rng = np.random.default_rng(seed)
    B, T, N, Fd = streams, cfg.steps, cfg.nodes, cfg.feat_dim
    x = np.zeros((B, T, N, Fd), np.float32)
    adj = np.zeros((B, T, N, N), np.float32)
    root = np.zeros((B, T), np.int64)
    action = np.zeros((B, T), np.int64)
    node_type = np.zeros((B, N), np.int64)
    regime_out = np.zeros((B, T), np.int64)

    for b in range(B):
        base_a, types = _make_graph(rng, N)
        node_type[b] = types
        # Reliability is hidden, persistent, and changes at the topology shift.
        reliability = rng.uniform(0.45, 1.0, N).astype(np.float32)
        adversarial = rng.choice(N, size=max(1, N // 6), replace=False)
        reliability[adversarial] *= -rng.uniform(0.35, 0.8, len(adversarial)).astype(np.float32)
        current_root = int(rng.integers(N))
        severity = float(rng.uniform(0.45, 1.0))
        prev_obs = np.zeros(N, np.float32)
        a = base_a.copy()

        for t in range(T):
            regime = 0 if t < T // 3 else (1 if t < 2 * T // 3 else 2)
            regime_out[b, t] = regime
            if t and rng.random() > 0.62:
                current_root = int(rng.integers(N))
                severity = float(rng.uniform(0.4, 1.0))
            else:
                severity = float(np.clip(severity + rng.normal(0, 0.08), 0.3, 1.0))

            # Dynamic topology: remove one live edge and add one plausible edge.
            if t in (T // 3, 2 * T // 3):
                edges = np.argwhere(np.triu(a, 1) > 0)
                if len(edges):
                    i, j = edges[int(rng.integers(len(edges)))]
                    a[i, j] = a[j, i] = 0
                for _ in range(20):
                    i, j = rng.integers(N, size=2)
                    if i != j and a[i, j] == 0:
                        a[i, j] = a[j, i] = 1; break
                # Rotate reliability ownership without exposing it.
                reliability = np.roll(reliability, int(rng.integers(1, N)))

            an = _normalize_adj(a)
            adj[b, t] = an
            filt = _graph_filter(an)
            impulse = np.zeros(N, np.float32); impulse[current_root] = severity
            latent = filt @ impulse
            latent /= max(float(np.max(np.abs(latent))), 1e-6)

            obs = reliability * latent + rng.normal(0, 0.08, N).astype(np.float32)
            missing = rng.random(N) < (0.10 + 0.05 * regime)
            age = rng.integers(0, 5, N).astype(np.float32) / 4.0
            # Copied-error regimes add correlated but non-independent evidence.
            if regime == 1:
                for i in rng.choice(N, size=N // 4, replace=False):
                    nbrs = np.flatnonzero(a[i] > 0)
                    if len(nbrs): obs[i] = obs[int(rng.choice(nbrs))] + rng.normal(0, 0.02)
            elif regime == 2:
                for i in rng.choice(N, size=N // 5, replace=False):
                    obs[i] *= -1.0

            visible = obs.copy(); visible[missing] = 0.0
            delta = visible - prev_obs
            prev_obs = visible.copy()
            alert = (np.abs(visible) > 0.42).astype(np.float32)
            local_quality = np.clip(np.abs(reliability) + rng.normal(0, 0.12, N), 0, 1)
            type_oh = np.eye(NUM_TYPES, dtype=np.float32)[types]
            # No root, reliability sign, regime, or action is exposed.
            feats = np.concatenate([
                visible[:, None], delta[:, None], alert[:, None], missing.astype(np.float32)[:, None],
                age[:, None], local_quality.astype(np.float32)[:, None], type_oh
            ], axis=1)
            x[b, t] = feats[:, :Fd]
            root[b, t] = current_root
            critical_nodes = np.flatnonzero((types == 2) | (types == 3))
            critical = float(latent[critical_nodes].mean()) if len(critical_nodes) else 0.0
            action[b, t] = _action_label(int(types[current_root]), severity, critical, regime)
    return GraphData(x, adj, root, action, node_type, regime_out)


def tensorize(data: GraphData, device: str = "cpu") -> Dict[str, Tensor]:
    return {
        "x": torch.tensor(data.x, device=device),
        "adj": torch.tensor(data.adj, device=device),
        "root": torch.tensor(data.root, device=device),
        "action": torch.tensor(data.action, device=device),
        "node_type": torch.tensor(data.node_type, device=device),
    }


class FlatMLP(nn.Module):
    def __init__(self, cfg: Config):
        super().__init__(); d = cfg.nodes * cfg.feat_dim + cfg.nodes * cfg.nodes
        self.net = nn.Sequential(nn.Linear(d, 128), nn.ReLU(), nn.Linear(128, 96), nn.ReLU())
        self.root = nn.Linear(96, cfg.nodes); self.action = nn.Linear(96, NUM_ACTIONS)
    def forward(self, x: Tensor, adj: Tensor, node_type: Tensor | None = None):
        z = torch.cat([x.flatten(2), adj.flatten(2)], -1); h = self.net(z)
        return self.root(h), self.action(h)


class CentralGRU(nn.Module):
    def __init__(self, cfg: Config):
        super().__init__(); d = cfg.nodes * cfg.feat_dim + cfg.nodes * cfg.nodes
        self.pre = nn.Linear(d, 96); self.gru = nn.GRU(96, 64, batch_first=True)
        self.root = nn.Linear(64, cfg.nodes); self.action = nn.Linear(64, NUM_ACTIONS)
    def forward(self, x: Tensor, adj: Tensor, node_type: Tensor | None = None):
        z = torch.relu(self.pre(torch.cat([x.flatten(2), adj.flatten(2)], -1))); h, _ = self.gru(z)
        return self.root(h), self.action(h)


class GraphConv(nn.Module):
    def __init__(self, din: int, dout: int):
        super().__init__(); self.self_lin = nn.Linear(din, dout); self.msg_lin = nn.Linear(din, dout)
    def forward(self, h: Tensor, adj: Tensor) -> Tensor:
        return torch.tanh(self.self_lin(h) + self.msg_lin(torch.matmul(adj, h)))


class GATLayer(nn.Module):
    def __init__(self, din: int, dout: int):
        super().__init__(); self.lin = nn.Linear(din, dout, bias=False); self.q = nn.Linear(dout, 1, bias=False); self.k = nn.Linear(dout, 1, bias=False)
    def forward(self, h: Tensor, adj: Tensor) -> Tensor:
        z = self.lin(h); scores = self.q(z) + self.k(z).transpose(-1, -2)
        scores = F.leaky_relu(scores, 0.2).masked_fill(adj <= 0, -1e4)
        return torch.tanh(torch.matmul(torch.softmax(scores, -1), z))


class StaticGCN(nn.Module):
    def __init__(self, cfg: Config):
        super().__init__(); self.g1 = GraphConv(cfg.feat_dim, 40); self.g2 = GraphConv(40, 40)
        self.root_head = nn.Linear(40, 1); self.action_head = nn.Sequential(nn.Linear(40, 32), nn.ReLU(), nn.Linear(32, NUM_ACTIONS))
    def forward(self, x: Tensor, adj: Tensor, node_type: Tensor | None = None):
        h = self.g2(self.g1(x, adj), adj); return self.root_head(h).squeeze(-1), self.action_head(h.mean(-2))


class StaticGAT(nn.Module):
    def __init__(self, cfg: Config):
        super().__init__(); self.g1 = GATLayer(cfg.feat_dim, 36); self.g2 = GATLayer(36, 36)
        self.root_head = nn.Linear(36, 1); self.action_head = nn.Sequential(nn.Linear(36, 28), nn.ReLU(), nn.Linear(28, NUM_ACTIONS))
    def forward(self, x: Tensor, adj: Tensor, node_type: Tensor | None = None):
        h = self.g2(self.g1(x, adj), adj); return self.root_head(h).squeeze(-1), self.action_head(h.mean(-2))


class TemporalGNN(nn.Module):
    def __init__(self, cfg: Config):
        super().__init__(); self.g1 = GraphConv(cfg.feat_dim, cfg.hidden); self.g2 = GraphConv(cfg.hidden, cfg.hidden)
        self.node_gru = nn.GRU(cfg.hidden, cfg.hidden, batch_first=True)
        self.root_head = nn.Linear(cfg.hidden, 1); self.action_head = nn.Sequential(nn.Linear(cfg.hidden, 32), nn.ReLU(), nn.Linear(32, NUM_ACTIONS))
    def forward(self, x: Tensor, adj: Tensor, node_type: Tensor | None = None):
        B,T,N,_=x.shape; h = self.g2(self.g1(x,adj),adj)
        seq=h.permute(0,2,1,3).reshape(B*N,T,-1); out,_=self.node_gru(seq)
        out=out.reshape(B,N,T,-1).permute(0,2,1,3)
        return self.root_head(out).squeeze(-1), self.action_head(out.mean(-2))


class QueenOfGanglia(nn.Module):
    """Type-owned local encoders, graph message passing, recurrent Queen."""
    def __init__(self, cfg: Config, use_graph: bool = True):
        super().__init__(); self.cfg=cfg; self.use_graph=use_graph
        self.local = nn.ModuleList([
            nn.Sequential(nn.Linear(cfg.feat_dim, 32), nn.Tanh(), nn.Linear(32, cfg.packet_dim), nn.Tanh())
            for _ in range(NUM_TYPES)
        ])
        self.graph1 = GraphConv(cfg.packet_dim, cfg.packet_dim)
        self.graph2 = GraphConv(cfg.packet_dim, cfg.packet_dim)
        self.node_gru = nn.GRU(cfg.packet_dim, cfg.packet_dim, batch_first=True)
        self.queen = nn.GRU(cfg.packet_dim, cfg.hidden, batch_first=True)
        self.root_head = nn.Sequential(nn.Linear(cfg.packet_dim + cfg.hidden, 28), nn.Tanh(), nn.Linear(28,1))
        self.action_head = nn.Sequential(nn.Linear(cfg.hidden, 32), nn.Tanh(), nn.Linear(32,NUM_ACTIONS))
    def encode_local(self, x: Tensor, node_type: Tensor) -> Tensor:
        # Every domain encoder is evaluated in one batched call; a one-hot type
        # mask selects the locally-owned packet for each node.
        candidates=torch.stack([enc(x) for enc in self.local],dim=-2)
        mask=F.one_hot(node_type,num_classes=NUM_TYPES).to(x.dtype)[:,None,:,:,None]
        return (candidates*mask).sum(dim=-2)
    def global_forward(self, packets: Tensor, adj: Tensor) -> Tuple[Tensor,Tensor]:
        B,T,N,D=packets.shape
        if self.use_graph: g=self.graph2(self.graph1(packets,adj),adj)
        else: g=packets
        seq=g.permute(0,2,1,3).reshape(B*N,T,D); node_h,_=self.node_gru(seq)
        node_h=node_h.reshape(B,N,T,D).permute(0,2,1,3)
        pooled=node_h.mean(-2); q,_=self.queen(pooled)
        qn=q.unsqueeze(-2).expand(-1,-1,N,-1)
        root=self.root_head(torch.cat([node_h,qn],-1)).squeeze(-1)
        action=self.action_head(q)
        return root,action
    def forward(self,x:Tensor,adj:Tensor,node_type:Tensor):
        return self.global_forward(self.encode_local(x,node_type),adj)


UTILITY = np.array([[10,-100,-100],[-6,10,-3],[-8,-3,10]],np.float64)

def utility_decision(prob: np.ndarray) -> np.ndarray:
    return np.einsum('...c,dc->...d',prob,UTILITY).argmax(-1)


def analytical_reverse_diffusion(data: GraphData) -> Tuple[np.ndarray,np.ndarray]:
    B,T,N,_=data.x.shape; roots=np.zeros((B,T),np.int64); actions=np.ones((B,T),np.int64)
    for b in range(B):
        for t in range(T):
            y=data.x[b,t,:,0]; observed=data.x[b,t,:,3]<.5
            M=_graph_filter(data.adj[b,t])
            scores=np.full(N,-1e9,float)
            for r in range(N):
                col=M[:,r]; mask=observed
                if mask.sum()>2:
                    # scale/sign invariant residual, intentionally ignorant of hidden reliability.
                    c=col[mask]; o=y[mask]; denom=float(c@c)+1e-6; scale=float(c@o)/denom
                    scores[r]=-float(np.mean((o-scale*c)**2))
            rr=int(np.argmax(scores)); roots[b,t]=rr
            typ=int(data.node_type[b,rr]); sev=float(np.max(np.abs(y)))
            actions[b,t]=0 if (sev>.72 and typ in (1,2)) else (1 if sev>.5 else 2)
    return roots,actions


def peak_rule(data: GraphData) -> Tuple[np.ndarray,np.ndarray]:
    roots=np.abs(data.x[:,:,:,0]).argmax(-1); B,T=roots.shape; acts=np.ones((B,T),np.int64)
    for b in range(B):
        for t in range(T):
            r=roots[b,t]; sev=np.max(np.abs(data.x[b,t,:,0])); typ=data.node_type[b,r]
            acts[b,t]=0 if sev>.72 and typ in (1,2) else (1 if sev>.5 else 2)
    return roots,acts


def metrics(data: GraphData, root_pred: np.ndarray, action_pred: np.ndarray) -> Dict[str,float]:
    root_acc=float((root_pred==data.root).mean()); action_acc=float((action_pred==data.action).mean())
    util=float(UTILITY[action_pred,data.action].mean())
    unsafe=float(((action_pred==0)&(data.action!=0)).mean())
    return {"root_accuracy":root_acc,"action_accuracy":action_acc,"expected_utility":util,"unsafe_action_rate":unsafe}


def predict(model: nn.Module, data: GraphData, batch: int = 64) -> Tuple[np.ndarray,np.ndarray]:
    model.eval(); roots=[]; acts=[]
    with torch.no_grad():
        td=tensorize(data)
        for s in range(0,len(data.x),batch):
            r,a=model(td['x'][s:s+batch],td['adj'][s:s+batch],td['node_type'][s:s+batch])
            roots.append(r.argmax(-1).cpu().numpy()); acts.append(utility_decision(torch.softmax(a,-1).cpu().numpy()))
    return np.concatenate(roots),np.concatenate(acts)


def _loss(root_logits:Tensor,action_logits:Tensor,root:Tensor,action:Tensor,cfg:Config)->Tensor:
    return cfg.root_loss_weight*F.cross_entropy(root_logits.reshape(-1,cfg.nodes),root.reshape(-1)) + cfg.action_loss_weight*F.cross_entropy(action_logits.reshape(-1,NUM_ACTIONS),action.reshape(-1))


def train_end_to_end(model:nn.Module,train:GraphData,val:GraphData,cfg:Config,seed:int)->nn.Module:
    seed_all(seed); td=tensorize(train); opt=torch.optim.AdamW(model.parameters(),lr=cfg.lr,weight_decay=cfg.weight_decay)
    best=copy.deepcopy(model.state_dict()); best_score=-1e9
    for ep in range(cfg.epochs):
        model.train(); order=torch.randperm(len(train.x))
        for s in range(0,len(order),cfg.batch):
            idx=order[s:s+cfg.batch]; opt.zero_grad()
            r,a=model(td['x'][idx],td['adj'][idx],td['node_type'][idx]); loss=_loss(r,a,td['root'][idx],td['action'][idx],cfg)
            loss.backward(); nn.utils.clip_grad_norm_(model.parameters(),3.0); opt.step()
        if ep>=cfg.epochs//3:
            rp,ap=predict(model,val); m=metrics(val,rp,ap); score=m['root_accuracy']+0.03*m['expected_utility']
            if score>best_score: best_score=score; best=copy.deepcopy(model.state_dict())
    model.load_state_dict(best); return model


def train_local_credit(model:QueenOfGanglia,train:GraphData,val:GraphData,cfg:Config,seed:int)->QueenOfGanglia:
    """Global modules learn from detached packets; local ganglia own packet updates."""
    seed_all(seed); td=tensorize(train)
    local_params=list(model.local.parameters()); global_params=[p for n,p in model.named_parameters() if not n.startswith('local.')]
    opt_l=torch.optim.AdamW(local_params,lr=cfg.lr,weight_decay=cfg.weight_decay)
    opt_g=torch.optim.AdamW(global_params,lr=cfg.lr,weight_decay=cfg.weight_decay)
    best=copy.deepcopy(model.state_dict()); best_score=-1e9
    for ep in range(cfg.epochs):
        model.train(); order=torch.randperm(len(train.x))
        for s in range(0,len(order),cfg.batch):
            idx=order[s:s+cfg.batch]; xb=td['x'][idx]; ab=td['adj'][idx]; nt=td['node_type'][idx]; yr=td['root'][idx]; ya=td['action'][idx]
            # Global step, packet boundary detached.
            with torch.no_grad(): packet=model.encode_local(xb,nt)
            packet_g=packet.detach().requires_grad_(True); opt_g.zero_grad()
            r,a=model.global_forward(packet_g,ab); loss=_loss(r,a,yr,ya,cfg); loss.backward(); packet_grad=packet_g.grad.detach().clone(); nn.utils.clip_grad_norm_(global_params,3.0); opt_g.step()
            # Locally-owned packet step using exact returned packet consequence.
            opt_l.zero_grad(); packet_l=model.encode_local(xb,nt); packet_l.backward(packet_grad)
            nn.utils.clip_grad_norm_(local_params,3.0); opt_l.step()
        if ep>=cfg.epochs//3:
            rp,ap=predict(model,val); m=metrics(val,rp,ap); score=m['root_accuracy']+0.03*m['expected_utility']
            if score>best_score: best_score=score; best=copy.deepcopy(model.state_dict())
    model.load_state_dict(best); return model


def tree_baseline(train:GraphData,test:GraphData,cfg:Config)->Tuple[np.ndarray,np.ndarray]:
    # Same information, flattened per timestep. Tree cannot exploit temporal recurrence.
    def flat(d:GraphData): return np.concatenate([d.x.reshape(len(d.x),cfg.steps,-1),d.adj.reshape(len(d.x),cfg.steps,-1)],-1)
    Xtr=flat(train).reshape(-1,cfg.nodes*cfg.feat_dim+cfg.nodes*cfg.nodes); Xte=flat(test).reshape(-1,Xtr.shape[-1])
    tr=DecisionTreeClassifier(max_depth=18,min_samples_leaf=6,random_state=0).fit(Xtr,train.root.reshape(-1))
    root=tr.predict(Xte).reshape(test.root.shape)
    ta=DecisionTreeClassifier(max_depth=14,min_samples_leaf=8,random_state=1).fit(Xtr,train.action.reshape(-1))
    prob=ta.predict_proba(Xte); full=np.zeros((len(prob),NUM_ACTIONS)); full[:,ta.classes_.astype(int)]=prob
    act=utility_decision(full).reshape(test.action.shape)
    return root,act


def run_seed(seed:int,cfg:Config,arms:Iterable[str]|None=None)->Dict[str,Any]:
    seed_all(seed)
    train=generate(seed,cfg.train_streams,cfg); val=generate(seed+1000,cfg.val_streams,cfg); test=generate(seed+10000,cfg.test_streams,cfg)
    requested=set(arms or ['peak_rule','reverse_diffusion','decision_tree','flat_mlp','central_gru','gcn','gat','temporal_gnn','queen_coupled','queen_local','queen_no_graph','queen_shuffled_edges'])
    out:Dict[str,Any]={"seed":seed,"config":asdict(cfg),"results":{}}
    def record(name,rootp,actp,seconds=0.0,params=0):
        d=metrics(test,rootp,actp); d.update({"train_seconds":seconds,"parameters":params}); out['results'][name]=d
    if 'peak_rule' in requested:
        st=time.perf_counter(); rp,ap=peak_rule(test); record('peak_rule',rp,ap,time.perf_counter()-st,0)
    if 'reverse_diffusion' in requested:
        st=time.perf_counter(); rp,ap=analytical_reverse_diffusion(test); record('reverse_diffusion',rp,ap,time.perf_counter()-st,0)
    if 'decision_tree' in requested:
        st=time.perf_counter(); rp,ap=tree_baseline(train,test,cfg); record('decision_tree',rp,ap,time.perf_counter()-st,0)
    constructors={
        'flat_mlp':lambda:FlatMLP(cfg),'central_gru':lambda:CentralGRU(cfg),'gcn':lambda:StaticGCN(cfg),'gat':lambda:StaticGAT(cfg),
        'temporal_gnn':lambda:TemporalGNN(cfg),'queen_coupled':lambda:QueenOfGanglia(cfg,True),'queen_local':lambda:QueenOfGanglia(cfg,True),
        'queen_no_graph':lambda:QueenOfGanglia(cfg,False),'queen_shuffled_edges':lambda:QueenOfGanglia(cfg,True),
    }
    for name,ctor in constructors.items():
        if name not in requested: continue
        model=ctor(); st=time.perf_counter()
        if name=='queen_local': model=train_local_credit(model,train,val,cfg,seed+37)
        else: model=train_end_to_end(model,train,val,cfg,seed+37)
        seconds=time.perf_counter()-st
        eval_data=test
        if name=='queen_shuffled_edges':
            rng=np.random.default_rng(seed+123); shuffled=test.adj.copy()
            for b in range(len(shuffled)):
                shuffled[b]=shuffled[int(rng.integers(len(shuffled)))]
            eval_data=GraphData(test.x,shuffled,test.root,test.action,test.node_type,test.regime)
        rp,ap=predict(model,eval_data); record(name,rp,ap,seconds,sum(p.numel() for p in model.parameters()))
        # Save selected models.
        if name in {'temporal_gnn','queen_coupled','queen_local'}:
            ck=HERE/'checkpoints'; ck.mkdir(exist_ok=True); torch.save(model.state_dict(),ck/f'{name}_seed{seed}.pt')
    return out


def aggregate(per_seed:List[Dict[str,Any]])->Dict[str,Any]:
    names=sorted(set.intersection(*(set(x['results']) for x in per_seed)))
    summary=[]
    for n in names:
        row={"arm":n}
        for key in ['root_accuracy','action_accuracy','expected_utility','unsafe_action_rate','train_seconds','parameters']:
            vals=np.array([s['results'][n][key] for s in per_seed],float); row[key+'_mean']=float(vals.mean()); row[key+'_std']=float(vals.std())
        summary.append(row)
    lookup={r['arm']:r for r in summary}
    gates={
        'graph_beats_flat_root': lookup.get('temporal_gnn',{}).get('root_accuracy_mean',0) >= lookup.get('central_gru',{}).get('root_accuracy_mean',1)+0.02,
        'queen_local_competitive_temporal_gnn': lookup.get('queen_local',{}).get('root_accuracy_mean',0) >= lookup.get('temporal_gnn',{}).get('root_accuracy_mean',1)-0.03,
        'local_ownership_gap_under_2pp': lookup.get('queen_local',{}).get('root_accuracy_mean',0) >= lookup.get('queen_coupled',{}).get('root_accuracy_mean',1)-0.02,
        'graph_topology_causal_drop': lookup.get('queen_local',{}).get('root_accuracy_mean',0) - lookup.get('queen_no_graph',{}).get('root_accuracy_mean',0) >= 0.08,
        'shuffled_edges_causal_drop': lookup.get('queen_local',{}).get('root_accuracy_mean',0) - lookup.get('queen_shuffled_edges',{}).get('root_accuracy_mean',0) >= 0.10,
        'queen_beats_reverse_rule': lookup.get('queen_local',{}).get('root_accuracy_mean',0) >= lookup.get('reverse_diffusion',{}).get('root_accuracy_mean',1)+0.05,
        'queen_positive_utility': lookup.get('queen_local',{}).get('expected_utility_mean',-1)>0,
        'unsafe_under_2pct': lookup.get('queen_local',{}).get('unsafe_action_rate_mean',1)<0.02,
    }
    return {'summary':summary,'gates':{k:bool(v) for k,v in gates.items()},'passed':int(sum(gates.values())),'total':len(gates)}


def main()->None:
    p=argparse.ArgumentParser(); p.add_argument('--seed',type=int); p.add_argument('--seeds',default='7,42,314'); p.add_argument('--out',type=Path,default=HERE/'reports'); p.add_argument('--epochs',type=int,default=18); p.add_argument('--quick',action='store_true'); p.add_argument('--arms',default='')
    a=p.parse_args(); cfg=Config(epochs=a.epochs)
    if a.quick: cfg.train_streams=80; cfg.val_streams=24; cfg.test_streams=32; cfg.epochs=4
    a.out.mkdir(parents=True,exist_ok=True); seeds=[a.seed] if a.seed is not None else [int(x) for x in a.seeds.split(',')]
    arms=[x for x in a.arms.split(',') if x] or None; per=[]
    for seed in seeds:
        result=run_seed(seed,cfg,arms); per.append(result); (a.out/f'seed_{seed}.json').write_text(json.dumps(result,indent=2))
        print(seed,json.dumps(result['results'],indent=2))
    if len(per)>1:
        agg=aggregate(per); (a.out/'aggregate.json').write_text(json.dumps(agg,indent=2)); print(json.dumps(agg,indent=2))
        with (a.out/'summary.csv').open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=agg['summary'][0].keys()); w.writeheader(); w.writerows(agg['summary'])
        (a.out/'gate_report.json').write_text(json.dumps({'gates':agg['gates'],'passed':agg['passed'],'total':agg['total']},indent=2))

if __name__=='__main__': main()
