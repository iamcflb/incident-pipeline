# O que é este projeto

Uma página para responder "este projeto serve para mim?" sem ler o README
inteiro. Para detalhes técnicos, ver [README](../README.md), [guia de
uso](guia-de-uso.md) e [backlog](backlog.md).

## O problema

Quando um pipeline quebra, o log bruto vai parar em algum lugar onde ninguém
olha: um chat, um arquivo em `/tmp`, um `kubectl logs` que expira. Três coisas
dão errado ao mesmo tempo:

1. o log **contém credenciais** (senha em string de conexão, token em header,
   JWT, chave de API) e é copiado para lugares inseguros;
2. alguém precisa **triar**: é Airflow? Kubernetes? Spark? Qual severidade?
3. quem vai resolver precisa de **causa provável**, não do log de 400 linhas.

## O que este projeto faz

Uma esteira de cinco etapas, cada uma um processo independente, coordenadas por
arquivos num volume compartilhado:

```
ENTRADA ─▶ REDATOR ─▶ TRIADOR ─▶ ESPECIALISTA ─▶ HANDOFF ─▶ canal (Chat/Discord/Slack/Jira/e-mail)
           remove     classifica  causa raiz +     monta e entrega
           segredos   domínio e   solução sugerida  o ticket
                      severidade
```

| Etapa | Responsabilidade | Garantia |
|---|---|---|
| **Ingest** | recebe `POST /ingest` e webhooks do Alertmanager | grava atômico (nunca arquivo pela metade) |
| **Redator** | remove senhas, tokens, JWT, chaves AWS, URLs de banco | o log bruto **nunca** é copiado para a saída |
| **Triador** | domínio, severidade, confiança, ambiguidade | heurística, calibrável por palavras-chave |
| **Especialista** | causa raiz, solução, ações imediatas/preventivas | LLM opcional; sem chave, usa base estática |
| **Handoff** | entrega no canal configurado | retenta em backoff; nunca "entrega" sem confirmar |

O que diferencia de um script de grep: **idempotência** (reiniciar não
reprocessa), **lease entre réplicas** (um incidente nunca vira dois tickets) e
**redação antes de qualquer saída** — inclusive antes do LLM.

## Modelo do projeto

**Projeto open source (Apache 2.0).** Qualquer pessoa ou time pode instalar,
usar e modificar. Não é SaaS, não tem plano pago, não tem telemetria, não
"chama casa": as credenciais e os logs ficam no seu cluster.

O que existe é o que está no repositório — não há serviço hospedado por trás.

### Três ambientes, três finalidades

| Ambiente | Imagem | Para quê |
|---|---|---|
| `dev` (branch `dev`) | `dev-<sha7>` | desenvolvimento: commit rastreável, 1 réplica |
| **demo** (branch `main`) | `demo` | **vitrine**: um ambiente que fica no ar para demonstrar e validar mudanças |
| `production` (tag estável) | `production` | uso real de quem adotou |

O ambiente **demo** não é o produto: é a instância pública onde o projeto se
mostra funcionando (e onde as mudanças da `main` são validadas antes de virar
release). Quem adota o projeto não depende dele — instala no próprio ambiente.

## Para quem é

- Times de plataforma/SRE com **dezenas a algumas centenas de incidentes por
  dia**, onde um humano ainda lê a maioria.
- Ambientes onde o log **não pode sair** da rede sem sanitização.
- Quem quer uma esteira pronta e auditável de "sanitizar → classificar →
  analisar → entregar" sem montar um stack de observabilidade completo.
- Quem quer **ler o código** antes de confiar nele: são ~5 mil linhas de
  Python + stdlib, sem framework web, sem dependência pesada.

## Para quem **não** é

Recusar cedo evita frustração depois:

- **Alta escala** (milhares de eventos/dia): a coordenação é por arquivo em PVC
  `ReadWriteOnce`; todos os agentes precisam cair no mesmo nó. S3/Kafka estão
  na Fase 2 e **não** implementados.
- **Quem precisa de escalonamento automático**: HPA/KEDA são proposta (ADR 005),
  **não implementados**. Hoje são réplicas estáticas.
- **Quem quer uma solução hospedada** (plug-and-play, sem operar nada): aqui é
  software para instalar, não serviço.
- **Quem já tem incident response maduro** (PagerDuty + runbooks + APM): isto
  não substitui nenhum deles.

## Como saber se está funcionando

Três sinais, em ordem de confiança:

1. **Entrega real**: o canal recebeu a mensagem. O `make e2e` exige isso
   (não aceita "arquivo existe em disco" como sucesso).
2. **Redação**: `grep` por um segredo conhecido no `.txt` limpo, no
   `.record.json` e no payload entregue — os três devem estar limpos.
3. **Todo incidente fecha**: em `/data/out/`, cada `.classificacao.json` tem um
   `.handoff.json` e o handoff **não** está em backoff. Incidente que entra e
   não fecha é incidente que a ferramenta comeu.

## Escopo declarado da v1.0.0

O beta (`v1.0.0-beta.1`) fecha o ciclo completo e roda localmente sem
credencial. Para chamar de 1.0.0, faltavam (em ordem de prioridade, ver
[backlog](backlog.md)):

1. **um único caminho de deploy** (B-18) — **RESOLVIDO**: Helm único, kustomize removido;
2. política de dados para LLM externo (B-14) — **RESOLVIDO** (`docs/politica-dados-llm.md`);
3. timeout explícito no cliente LLM (B-15) — **RESOLVIDO** (`LLM_TIMEOUT_SECONDS=60`);
4. secret que não é zerado por `apply` (B-21) — **RESOLVIDO** (o chart não cria `Secret`);
5. cobertura dos agentes de ~73% para 80% (B-12) — **ABERTO** (medido: 58–74%).

Critério de pronto: um time que nunca viu o projeto consegue instalá-lo e
alimentá-lo seguindo só a documentação, sem `kubectl exec` e sem pedir ajuda.

**Estado em 2026-12-20 — v1.0.0:** os cinco itens foram fechados (o quarto e o
quinto por remoção do kustomize) e a tag `v1.0.0` foi publicada. **B-12**
(cobertura 80%) foi rebaixado a P1 — não bloqueia instalar nem alimentar. A
documentação foi alinhada ao Helm único (README, CONTRIBUTING, `docs/index.html`,
guia-de-uso, COMO-RETOMAR). Escopo completo em
[release-v1.0.0.md](release-v1.0.0.md).
