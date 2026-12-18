{{- define "ia.name" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "ia.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "ia.labels" -}}
app.kubernetes.io/name: {{ include "ia.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "ia.selectorLabels" -}}
app.kubernetes.io/name: {{ include "ia.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "ia.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "ia.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "ia.secretName" -}}
{{- default (include "ia.fullname" .) .Values.existingSecret -}}
{{- end -}}

{{- define "ia.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- end -}}

{{- define "ia.env" -}}
- name: AUTOPILOT_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "ia.secretName" . }}
      key: {{ .Values.secretKeys.databaseUrl }}
- name: AUTOPILOT_WEBHOOK_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "ia.secretName" . }}
      key: {{ .Values.secretKeys.webhookToken }}
- name: AUTOPILOT_API_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "ia.secretName" . }}
      key: {{ .Values.secretKeys.apiToken }}
- name: AUTOPILOT_SLACK_WEBHOOK_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "ia.secretName" . }}
      key: {{ .Values.secretKeys.slackWebhookUrl }}
      optional: true
{{- end -}}

{{- define "ia.securityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
capabilities:
  drop: ["ALL"]
{{- end -}}
