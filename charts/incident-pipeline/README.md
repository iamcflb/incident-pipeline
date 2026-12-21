# Helm Chart — `incident-pipeline`

Chart GitOps-ready (Argo CD / Flux) para implantar os quatro micro-agentes com:

- **`existingSecret`** obrigatório para credenciais (nunca cria `Secret` vazio que sobrescreveria SealedSecrets/Vault em sync).
- **PVC opcional**: `storage.existingClaim` aponta para um PVC gerenciado fora do chart (GitOps); vazio, o chart cria `<release>-data` com `storage.storageClassName`/`storage.size`. No cluster `zoio` o PVC vive no repo `infra` e `values-dev.yaml` define `existingClaim: incident-pipeline-data`.
- **Least privilege**: `automountServiceAccountToken: false`, sem Roles de leitura de Secrets, Pod Security Standards (`readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`).
- **Isolamento de volume**: apenas `agent-redator` (e opcionalmente `agent-ingest`) montam `subPath: in`; os demais montam somente `out` e `.state`.
- **NetworkPolicies** por padrão (default-deny + egress externo restrito a `especialista` e `handoff`).
- **Extensibilidade por ConfigMap**: padrões extras de redação (`customConfig.redactionPatternsConfigMap`), keywords extras do Triador (`customConfig.triadorKeywordsConfigMap`) e runbooks customizados (`customConfig.especialistaKbConfigMap`).
- **Observabilidade**: `Service` por agente expondo `/metrics` + `ServiceMonitor` opcional (`metrics.serviceMonitor.enabled: true`).

## Uso rápido com Argo CD (multi-source)

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: incident-pipeline
  namespace: argocd
spec:
  sources:
    - repoURL: https://github.com/iamcflb/incident-pipeline.git
      targetRevision: main
      path: charts/incident-pipeline
      helm:
        valueFiles:
          - $values/envs/prd/values.yaml
    - repoURL: https://git.example.com/platform/deploy-incident-pipeline.git
      targetRevision: main
      ref: values
    - repoURL: https://git.example.com/platform/deploy-incident-pipeline.git
      targetRevision: main
      path: envs/prd/sealed-secrets
```
