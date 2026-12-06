# KEDA add-on evidence (D-039, PR #44)

Captured 2026-12-06T01:31:56Z. Apply run 47593171312: plan job passed (destroy/replace guard), gate approved by the orchestrator under D-038 class 1 after a local read-only plan at 0b3f631 showed `0 to add, 1 to change, 0 to destroy` (only `+ workload_autoscaler_profile { keda_enabled = true }`). Apply: `Modifications complete after 2m4s`, `Apply complete! Resources: 0 added, 1 changed, 0 destroyed.` (01:28:58–01:31:19Z).

`healthz_probe.csv`: every probe during the apply returned 200 (no downtime).

## KEDA pods and API
```
keda-admission-webhooks-558cf8b99f-vbr7n 1/1 Running
keda-admission-webhooks-558cf8b99f-vsnq5 1/1 Running
keda-operator-867f8485cd-dk644 1/1 Running
keda-operator-867f8485cd-sxwmh 1/1 Running
keda-operator-metrics-apiserver-7bcd7c469-vpcbx 1/1 Running
keda-operator-metrics-apiserver-7bcd7c469-zg8ch 1/1 Running
external.metrics.k8s.io -> keda-operator-metrics-apiserver available=True
cloudeventsources.eventing.keda.sh
clustercloudeventsources.eventing.keda.sh
clustertriggerauthentications.keda.sh
scaledjobs.keda.sh
scaledobjects.keda.sh
triggerauthentications.keda.sh
```

## KEDA requests (per pod; 2 replicas each)
```
NAME                                  REPLICAS   CPU        MEM
keda-admission-webhooks               2          10m        10Mi
keda-operator                         2          100m       100Mi
keda-operator-metrics-apiserver       2          100m       100Mi
```

## kubectl describe node (Allocated resources) after enabling
```
Allocated resources:
  (Total limits may be over 100 percent, i.e., overcommitted.)
  Resource           Requests      Limits
  --------           --------      ------
  cpu                2212m (57%)   37492m (971%)
  memory             4224Mi (35%)  66666784Ki (552%)
```

Before enabling: 1792m (46%) CPU / 3804Mi requested (docs/evidence/2026-12-05-node-resize). KEDA adds 420m CPU / 420Mi.
