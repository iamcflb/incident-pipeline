# Política de Dados para LLM Externo (B-14)

Define as regras mínimas para habilitar `USAR_LLM=true` no `agent-especialista`
em ambientes de homologação e produção.

## 1. Padrão seguro (opt-in explícito)

- O default do chart Helm e dos manifests é **`USAR_LLM=false`** (análise local
  via base de conhecimento estática, zero tráfego externo).
- Nenhum conteúdo bruto (`bruto_*`) jamais é enviado ao LLM: o `Especialista`
  só lê artefatos já sanitizados pelo `Redator` (remoção de senhas, tokens,
  chaves PEM, JDBC, webhooks e padrões customizados).

## 2. Classificação de provedores

| Nível | Provedor | Uso permitido |
|---|---|---|
| **Preferencial (interno)** | LLM local/corporativo via `LLM_BASE_URL` (Ollama, vLLM, LiteLLM na mesma VPC/rede) | HML e PRD sem restrição de saída externa |
| **Externo aprovado** | API externa com contrato corporativo (zero data retention / sem treino em dados do cliente) | HML e PRD mediante aprovação formal do dono do ambiente |
| **Externo público / free** | Ex.: modelos `:free` em roteadores públicos | **Apenas testes locais / alertas sintéticos ou anonimizados** — proibido em PRD com logs reais |

## 3. Controles obrigatórios

1. **Sanitização antes do envio:** `Redator` ativo com `PADROES_CUSTOMIZADOS_PATH`
   cobrindo domínios internos, IPs e credenciais específicas do cliente.
2. **Chave com menor privilégio:** usar exclusivamente chave de inferência
   (nunca Management/Admin key), armazenada fora do Git (Secret externo /
   SealedSecret / Vault).
3. **Timeout e fallback:** `LLM_TIMEOUT_SECONDS` (default `60`) e
   `LLM_MAX_RETRIES` (default `1`) garantem que falhas ou lentidão caiam no
   fallback estático sem travar a fila.
4. **Auditoria de origem:** toda análise grava `origem_analise`
   (`LLM (<modelo>)` ou `fallback estático (KB)`) em `*.classificacao.analise.json`,
   em `*.record.json` e na seção **Resumo** do card entregue pelo `Handoff`.
