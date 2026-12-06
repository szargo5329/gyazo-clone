# Node resize evidence (D-037)

Captured 2026-12-06T00:08:28Z by the orchestrator. Apply run: 47578409196.

## az aks nodepool list
```
Name    VmSize           Count    State
------  ---------------  -------  ---------
system  Standard_D4s_v6  1        Succeeded
```

## Public endpoints
```
/healthz 200
/readyz 200
```

## Managed Prometheus (kube-state-metrics), per node
```
query: sum by (node) (kube_node_status_allocatable{resource="cpu"})
   aks-system-37964184-vmss000000 3.86
query: sum by (node) (kube_pod_container_resource_requests{resource="cpu"})
   aks-system-37964184-vmss000000 1.692
query: sum by (node) (kube_node_status_allocatable{resource="memory"})/2^30
   aks-system-37964184-vmss000000 11.515342712402344
query: sum by (node) (kube_pod_container_resource_requests{resource="memory"})/2^30
   aks-system-37964184-vmss000000 3.6171875
query: sum(kube_pod_status_phase{phase=~"Pending|Failed"})
   (all) 0
```

`healthz_probe.csv`: `/healthz` every ~5 s from apply start (23:56 UTC) until about 3 minutes after the run finished (00:05:25 → last probe 00:08:15). Code 000 = timeout/connection failure; 503 = Envoy had no healthy upstream.

## kubectl describe node (Allocated resources)
Captured 2026-12-06T01:07:07Z.
```
Allocated resources:
  (Total limits may be over 100 percent, i.e., overcommitted.)
  Resource           Requests      Limits
  --------           --------      ------
  cpu                1792m (46%)   33392m (865%)
  memory             3804Mi (32%)  62365984Ki (516%)
```
