# Ciclos — o que vem depois da v1.0.1

O backlog guarda os itens; este documento guarda a **ordem** e o porquê. Um
ciclo é um recorte temático com critério de pronto próprio — foi assim que a
1.0.0 saiu: 5 itens, 4 fechados, e o quinto (B-12) ficou declaradamente de
fora em vez de travara a tag.

**Estado:** v1.0.1 publicada em 2026-12-20 (372 testes, CI verde).
Itens abertos: **B-12, B-13, B-17, B-20, B-23, B-30..B-34**.

---

## A ordem, em uma linha

| # | Ciclo | Itens | Por que primeiro |
|---|---|---|---|
| **S** | Segurança | B-30..B-34 | é o que ainda impede usar com log real de produção |
| **C** | Contexto | B-13, B-23 | o LLM só vê o alerta; a análise com log é o pedido original |
| **D** | Dívida técnica | B-12, B-17, B-20 | torna o próximo ciclo mais barato (cobertura, config, preflight) |
| — | Fase 2 | streaming, S3/Kafka, HPA | quando o PVC RWO ou o volume doerem de verdade |

Cada ciclo termina em **tag** (`v1.1.0`, `v1.2.0`…), seção no `CHANGELOG.md` e
um parágrafo de limitações no doc de release — mesmo rito da 1.0.0.

---

## Ciclo S — Segurança (candidato a `v1.1.0`)

Objetivo: fechar o plano de segurança de 2026-12-16 inteiro. Hoje o que existe
é o plano com 5 itens abertos (B-30..B-34), cada um medido no código.

| Item | O que é | Custo |
|---|---|---|
| **B-33** | Ruff `S` (bandit) ligado nos 6 `ruff.toml`: 7 achados, todos benignos (3× S104 bind 0.0.0.0, 1× S101, 2× S110) | baixo — gate de regressão |
| **B-30** | PII/LGPD + entropia de Shannon na redação (CPF, e-mail, principal Kerberos, IP/host interno; segredo genérico sem formato) | médio — **medir FP antes**: FP destrói diagnóstico |
| **B-31** | Output guardrails do Especialista: schema declarado (pydantic) e rejeitar/marcar `solucao_sugerida` com `kubectl delete`, `rm -rf`, `--force`, `curl \| sh` | médio |
| **B-32** | SSRF no `post_webhook`: bloquear IP privado/link-local/metadata resolvendo DNS antes e depois do redirect | baixo (hoje a URL vem do Secret — o risco muda de classe se virar configurável) |
| **B-34** | HMAC no webhook do Alertmanager, com timestamp anti-replay | médio — o Alertmanager não assina nativo: precisa de relay/sidecar |
| **S-06 (resto)** | imagem base por digest, SBOM, cosign, deploy por digest | médio — é o que falta do S-06 |

**Critério de pronto:** `ruff check` com `S` ativo nos 6 pacotes; um teste
negativo por item (payload com PII/entropia → redatado; saída com comando
destrutivo → marcada; webhook para `169.254.169.254` → recusado; assinatura
HMAC errada → 401); `docs/politica-dados-llm.md` atualizado com o que a redação
passa a cobrir.

**Risco a aceitar:** B-34 pode virar só "avaliado e adiado" se o custo
operacional do relay não se pagar — o Bearer atual já é fail-closed e compara
com `hmac.compare_digest`. Decidir explicitamente e registrar no item.

---

## Ciclo C — Contexto (candidato a `v1.2.0`)

Objetivo: o Especialista sai de "só o alerta" para "alerta + log do pod", e o
painel passa a medir o que importa.

- **B-13 · Logs do pod no LLM.** Buscar os últimos logs (Loki ou `pods/log` com
  RBAC read-only e allowlist de namespace) e **passar pelo Redator antes** de
  enviar ao modelo. Depois do ciclo S a redação cobre PII/entropia — por isso
  S vem primeiro.
- **B-23 · Instrumentar o que o painel já promete.** Latência por etapa, taxa
  de entrega por canal e classificações por domínio existem no código e não no
  `/metrics`; o dashboard já foi corrigido para as 5 métricas reais, falta
  emitir as úteis.
- **Loki/Alloy.** O alloy saiu do CrashLoop (2/2 `Running`, 1 restart,
  2026-12-20); o `lokiUrl` do `values-dev.yaml` já aponta para
  `http://loki.monitoring:3100`. O B-13 é o primeiro consumidor real disso.

**Critério de pronto:** um incidente real gera análise citando linha do log,
com segredo removido no caminho (teste com segredo sintético); `make e2e`
continua verde; as novas métricas aparecem no `/metrics` de cada agente e no
painel; `docs/politica-dados-llm.md` declara que o log passa a ir para o LLM
(com o Redator antes).

---

## Ciclo D — Dívida técnica (candidato a `v1.3.0`)

Objetivo: o próximo ciclo fica mais barato de fazer.

- **B-12 · Cobertura 58–74% → 80%** nos `main.py` (shared 87%, redator 72%,
  triador 58%, especialista 69%, handoff 74%). Era P1 desde a 1.0.0; é o único
  item que ficou aberto por decisão explícita.
- **B-17 · `pipeline-config` único** (ConfigMap para o não secreto, Secret para
  credenciais) — hoje a configuração está espalhada por envs, Secret e values.
- **B-20 · `doctor` dentro do cluster** (Job/CronJob de preflight) — depende do
  B-17: detecta secret vazio e canal quebrado sem `kubectl exec`.

**Critério de pronto:** cobertura ≥ 80% em cada pacote (medida no CI); o
`doctor` roda como Job e falha o preflight com diagnóstico legível; o
`values.yaml` só tem o que é infraestrutura (o resto no `pipeline-config`).

---

## Fase 2 — fora de escopo até doer

- **Streaming no Redator** para logs > 50 MB.
- **S3/Kafka** (ADR 002 Fase 2) — quando o PVC `ReadWriteOnce` limitar escala
  multi-nó.
- **HPA/KEDA** (ADR 005) — depende de fila compartilhada/Kafka.

---

## O que **não** entra

- Reabrir decisões da 1.0.0: Helm único (B-18), chart não cria Secret (B-21),
  modelo sem default embutido, prompt de execução só com metadados (B-25).
- Reescrever o histórico: o `v1.0.0` é imutável; correção sai como patch
  (`v1.0.1` fez isso com o alerta de scrape).
