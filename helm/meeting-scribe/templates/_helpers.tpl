{{/*
Render a pinned image reference. When .digest is set, emits repo@sha256:...
ignoring .tag (digest is immutable). Falls back to repo:tag when absent.
Usage: {{ include "meeting-scribe.image" .Values.images.tts }}
*/}}
{{- define "meeting-scribe.image" -}}
{{- if .digest -}}
{{ .repository }}@{{ .digest }}
{{- else -}}
{{ .repository }}:{{ .tag }}
{{- end -}}
{{- end }}

{{/*
Expand the name of the chart.
*/}}
{{- define "meeting-scribe.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this.
*/}}
{{- define "meeting-scribe.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "meeting-scribe.labels" -}}
app.kubernetes.io/name: {{ include "meeting-scribe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "meeting-scribe.selectorLabels" -}}
app.kubernetes.io/name: {{ include "meeting-scribe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Selector labels - pyannote
*/}}
{{- define "meeting-scribe.pyannote.selectorLabels" -}}
app.kubernetes.io/name: {{ include "meeting-scribe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: pyannote
{{- end }}

{{/*
Labels - pyannote
*/}}
{{- define "meeting-scribe.pyannote.labels" -}}
{{ include "meeting-scribe.labels" . }}
app.kubernetes.io/component: pyannote
{{- end }}

{{/*
Fullname - pyannote
*/}}
{{- define "meeting-scribe.pyannote.fullname" -}}
{{- printf "%s-%s" .Release.Name "pyannote" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Selector labels - tts
*/}}
{{- define "meeting-scribe.tts.selectorLabels" -}}
app.kubernetes.io/name: {{ include "meeting-scribe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: tts
{{- end }}

{{/*
Labels - tts
*/}}
{{- define "meeting-scribe.tts.labels" -}}
{{ include "meeting-scribe.labels" . }}
app.kubernetes.io/component: tts
{{- end }}

{{/*
Fullname - tts
*/}}
{{- define "meeting-scribe.tts.fullname" -}}
{{- printf "%s-%s" .Release.Name "tts" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Selector labels - vllm-asr
*/}}
{{- define "meeting-scribe.vllmAsr.selectorLabels" -}}
app.kubernetes.io/name: {{ include "meeting-scribe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: vllm-asr
{{- end }}

{{/*
Labels - vllm-asr
*/}}
{{- define "meeting-scribe.vllmAsr.labels" -}}
{{ include "meeting-scribe.labels" . }}
app.kubernetes.io/component: vllm-asr
{{- end }}

{{/*
Fullname - vllm-asr
*/}}
{{- define "meeting-scribe.vllmAsr.fullname" -}}
{{- printf "%s-%s" .Release.Name "vllm-asr" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Selector labels - autoheal
*/}}
{{- define "meeting-scribe.autoheal.selectorLabels" -}}
app.kubernetes.io/name: {{ include "meeting-scribe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: autoheal
{{- end }}

{{/*
Labels - autoheal
*/}}
{{- define "meeting-scribe.autoheal.labels" -}}
{{ include "meeting-scribe.labels" . }}
app.kubernetes.io/component: autoheal
{{- end }}
