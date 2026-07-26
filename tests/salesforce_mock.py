from __future__ import annotations

import csv
import io
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx


def _field(name,type='string',**kw):
    base={'name':name,'label':name,'type':type,'nillable':True,'createable':True,'updateable':True,'calculated':False,'length':255,'precision':18,'scale':2,'referenceTo':[],'relationshipName':None,'externalId':False,'unique':False,'picklistValues':[]}
    base.update(kw); return base


DESCRIBES={
 'Account': {'name':'Account','label':'Account','keyPrefix':'001','queryable':True,'createable':True,'updateable':True,'deletable':True,'custom':False,'fields':[
    _field('Id','id',createable=False,updateable=False,nillable=False,length=18),
    _field('Name',nillable=False,length=255),_field('Industry','picklist',picklistValues=[{'value':'Technology','active':True},{'value':'Finance','active':True}]),
    _field('External_Id__c',externalId=True,unique=True),_field('OwnerId','reference',referenceTo=['User'],relationshipName='Owner',length=18),
    _field('LastModifiedDate','datetime',createable=False,updateable=False),
 ],'childRelationships':[{'childSObject':'Contact','field':'AccountId','relationshipName':'Contacts'}]},
 'Contact': {'name':'Contact','label':'Contact','keyPrefix':'003','queryable':True,'createable':True,'updateable':True,'deletable':True,'custom':False,'fields':[
    _field('Id','id',createable=False,updateable=False,nillable=False,length=18),_field('LastName',nillable=False),
    _field('Email','email'),_field('AccountId','reference',referenceTo=['Account'],relationshipName='Account',length=18),
    _field('LastModifiedDate','datetime',createable=False,updateable=False),
 ],'childRelationships':[]},
 'Opportunity': {'name':'Opportunity','label':'Opportunity','keyPrefix':'006','queryable':True,'createable':True,'updateable':True,'deletable':True,'custom':False,'fields':[
    _field('Id','id',createable=False,updateable=False,nillable=False,length=18),_field('Name',nillable=False),
    _field('AccountId','reference',referenceTo=['Account'],relationshipName='Account',length=18),_field('Amount','currency'),
    _field('StageName','picklist',nillable=False,picklistValues=[{'value':'Prospecting','active':True},{'value':'Closed Won','active':True}]),
    _field('CloseDate','date',nillable=False),_field('LastModifiedDate','datetime',createable=False,updateable=False),
 ],'childRelationships':[]},
 'Case': {'name':'Case','label':'Case','keyPrefix':'500','queryable':True,'createable':True,'updateable':True,'deletable':True,'custom':False,'fields':[
    _field('Id','id',createable=False,updateable=False,nillable=False,length=18),_field('Subject'),_field('Status','picklist',picklistValues=[{'value':'New','active':True},{'value':'Closed','active':True}]),
    _field('AccountId','reference',referenceTo=['Account'],relationshipName='Account',length=18),_field('ContactId','reference',referenceTo=['Contact'],relationshipName='Contact',length=18),
    _field('LastModifiedDate','datetime',createable=False,updateable=False),
 ],'childRelationships':[]},
 'User': {'name':'User','label':'User','keyPrefix':'005','queryable':True,'createable':False,'updateable':False,'deletable':False,'custom':False,'fields':[_field('Id','id',createable=False,updateable=False,nillable=False,length=18),_field('Name',createable=False,updateable=False)],'childRelationships':[]},
}


class MockSalesforceOrg:
    def __init__(self):
        self.records={
          'Account':{'001A':{'Id':'001A','Name':'Acme','Industry':'Technology','External_Id__c':'acct-acme','OwnerId':'005U','LastModifiedDate':'2026-07-26T10:00:00.000Z'}},
          'Contact':{'003C':{'Id':'003C','LastName':'Jones','Email':'j@example.com','AccountId':'001A','LastModifiedDate':'2026-07-26T10:01:00.000Z'}},
          'Opportunity':{'006O':{'Id':'006O','Name':'Renewal','AccountId':'001A','Amount':50000,'StageName':'Prospecting','CloseDate':'2026-12-31','LastModifiedDate':'2026-07-26T10:02:00.000Z'}},
          'Case':{'500K':{'Id':'500K','Subject':'Invoice mismatch','Status':'New','AccountId':'001A','ContactId':'003C','LastModifiedDate':'2026-07-26T10:03:00.000Z'}},
          'User':{'005U':{'Id':'005U','Name':'Owner One'}},
        }
        self.counter=100
        self.jobs={}

    def transport(self): return httpx.MockTransport(self.handle)

    def _json(self,status,body,headers=None): return httpx.Response(status,json=body,headers={'Sforce-Limit-Info':'api-usage=25/15000',**(headers or {})})

    def handle(self,request:httpx.Request)->httpx.Response:
        path=request.url.path; method=request.method
        if path=='/services/oauth2/token':
            return self._json(200,{'access_token':'mock-token','instance_url':'https://mock.my.salesforce.com','issued_at':'1785088800000','expires_in':7200,'id':'https://login.salesforce.com/id/00DORG/005USER'})
        if path=='/services/data': return self._json(200,[{'version':'67.0','label':'Summer 26','url':'/services/data/v67.0'}])
        root='/services/data/v67.0'
        if path==root+'/limits': return self._json(200,{'DailyApiRequests':{'Max':15000,'Remaining':14975}})
        if path==root+'/sobjects':
            return self._json(200,{'encoding':'UTF-8','maxBatchSize':200,'sobjects':[{k:v.get(k) for k in ('name','label','keyPrefix','queryable','createable','updateable','deletable','custom')} for v in DESCRIBES.values()]})
        m=re.fullmatch(root+r'/sobjects/([^/]+)/describe',path)
        if m: return self._json(200,DESCRIBES[m.group(1)])
        m=re.fullmatch(root+r'/sobjects/([^/]+)(?:/([^/]+))?(?:/([^/]+)/([^/]+))?',path)
        if m:
            obj,part1,ext_field,ext_value=m.groups()
            if method=='POST' and part1 is None:
                self.counter+=1; rid=(DESCRIBES[obj]['keyPrefix'] or 'a00')+str(self.counter)
                body=json.loads(request.content or b'{}'); self.records.setdefault(obj,{})[rid]={'Id':rid,**body}
                return self._json(201,{'id':rid,'success':True,'errors':[]})
            if method=='PATCH' and ext_field:
                body=json.loads(request.content or b'{}')
                found=next((r for r in self.records.setdefault(obj,{}).values() if str(r.get(ext_field))==ext_value),None)
                if found: found.update(body); return httpx.Response(204)
                self.counter+=1; rid=(DESCRIBES[obj]['keyPrefix'] or 'a00')+str(self.counter); self.records[obj][rid]={'Id':rid,ext_field:ext_value,**body}; return self._json(201,{'id':rid,'success':True,'created':True})
            if part1:
                rid=part1
                if method=='GET':
                    row=self.records.get(obj,{}).get(rid)
                    return self._json(200,row) if row else self._json(404,[{'errorCode':'NOT_FOUND','message':'record not found'}])
                if method=='PATCH': self.records[obj][rid].update(json.loads(request.content or b'{}')); return httpx.Response(204)
                if method=='DELETE': self.records[obj].pop(rid,None); return httpx.Response(204)
        if path in {root+'/query',root+'/queryAll'}:
            q=parse_qs(request.url.query.decode()).get('q',[''])[0]
            obj=re.search(r'\bFROM\s+([A-Za-z0-9_]+)',q,re.I).group(1)
            fields=[x.strip() for x in re.search(r'SELECT\s+(.+?)\s+FROM',q,re.I).group(1).split(',')]
            rows=[]
            for record in self.records.get(obj,{}).values():
                rows.append({'attributes':{'type':obj},**{f:record.get(f) for f in fields}})
            return self._json(200,{'totalSize':len(rows),'done':True,'records':rows})
        if path==root+'/search': return self._json(200,{'searchRecords':[]})
        if path==root+'/composite' and method=='POST':
            body=json.loads(request.content); responses=[]
            for sub in body['compositeRequest']:
                responses.append({'body':{'id':'001COMP','success':True},'httpHeaders':{},'httpStatusCode':201,'referenceId':sub['referenceId']})
            return self._json(200,{'compositeResponse':responses})
        if path==root+'/composite/graph' and method=='POST':
            body=json.loads(request.content); return self._json(200,{'graphs':[{'graphId':g['graphId'],'isSuccessful':True,'graphResponse':{'compositeResponse':[]}} for g in body['graphs']]})
        if path==root+'/composite/sobjects' and method=='POST':
            body=json.loads(request.content); return self._json(200,[{'id':f'001COL{i}','success':True,'errors':[]} for i,_ in enumerate(body['records'])])
        if path==root+'/jobs/ingest' and method=='POST':
            jid='750JOB'; self.jobs[jid]={'state':'Open','body':json.loads(request.content)}; return self._json(201,{'id':jid,'state':'Open'})
        if path==root+'/jobs/ingest/750JOB/batches' and method=='PUT': self.jobs['750JOB']['csv']=request.content.decode(); return httpx.Response(201)
        if path==root+'/jobs/ingest/750JOB' and method=='PATCH': self.jobs['750JOB']['state']='UploadComplete'; return self._json(200,{'id':'750JOB','state':'UploadComplete'})
        if path==root+'/jobs/ingest/750JOB' and method=='GET': return self._json(200,{'id':'750JOB','state':self.jobs['750JOB']['state'],**self.jobs['750JOB']['body']})
        if path==root+'/jobs/query' and method=='POST':
            self.jobs['750QUERY']={'state':'UploadComplete','body':json.loads(request.content)}; return self._json(201,{'id':'750QUERY','state':'UploadComplete'})
        if path==root+'/jobs/query/750QUERY' and method=='GET': return self._json(200,{'id':'750QUERY','state':'JobComplete',**self.jobs['750QUERY']['body']})
        if path==root+'/jobs/query/750QUERY/results' and method=='GET':
            return httpx.Response(200,text='Id,Name\n001A,Acme\n',headers={'Content-Type':'text/csv','Sforce-Locator':'null'})
        if path.endswith('/successfulResults'):
            return httpx.Response(200,text='sf__Id,sf__Created\n001A,true\n',headers={'Content-Type':'text/csv'})
        return self._json(404,[{'errorCode':'NOT_FOUND','message':f'unhandled {method} {path}'}])
