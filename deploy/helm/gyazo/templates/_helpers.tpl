{{- /*
Named templates: snippets shared by the other files. Files starting with "_" render no
Kubernetes objects. Use one with:  {{- include "gyazo.labels" . | nindent 4 }}
(nindent 4 = start on a new line, indent by 4 spaces).
*/ -}}

{{- /* Labels on every object. Never used in selectors, which are immutable. */ -}}
{{- define "gyazo.labels" -}}
app.kubernetes.io/part-of: gyazo-clone
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- /* Pod-level security, the same for every pod. 10001 is the USER in the Dockerfiles. */ -}}
{{- define "gyazo.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- /* Container-level security, needed for Pod Security Admission "restricted" (D-027). */ -}}
{{- define "gyazo.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
runAsNonRoot: true
runAsUser: 10001
capabilities:
  drop: ["ALL"]
{{- end -}}

{{- /* Storage settings, the same for api and worker. "entra" = workload identity (D-019). */ -}}
{{- define "gyazo.storageEnv" -}}
- name: STORAGE_AUTH_MODE
  value: entra
- name: STORAGE_ACCOUNT_NAME
  value: {{ .Values.storage.accountName | quote }}
- name: STORAGE_CONTAINER
  value: {{ .Values.storage.container | quote }}
- name: STORAGE_QUEUE
  value: {{ .Values.storage.queue | quote }}
- name: STORAGE_TABLE
  value: {{ .Values.storage.table | quote }}
{{- end -}}
