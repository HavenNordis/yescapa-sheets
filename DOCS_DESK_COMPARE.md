# Arquivo de documentos — comparação folha × Haven Desk

Estado a 22/12/2026. Primeiro passo para o Desk ser a fonte principal sem Google Sheets.
**Nada foi desligado.** O `drive_archiver` e o `checklist_runner` continuam a decidir pela folha.

## O que o robô faz agora (`docs_desk_compare.py`)

- Só leitura: lê as abas `Reservas`, `Documentos` e `Checklists` e nunca escreve. Há um teste que falha se tentar escrever.
- Não faz upload, não envia PDFs, não envia mensagens.
- Pergunta ao Desk o que ele sabe de cada referência, mas só se houver leitura configurada.
- Compara a ação que cada lado tomaria por tipo de documento: Contrato, Seguro, Fatura e Checklist.
- Regista as divergências e a causa de cada uma.
- Está desligado por omissão. Liga-se com `DOCS_DESK_COMPARE=true`.
- Sem `DOCS_DESK_READ_URL` e `DOCS_DESK_READ_TOKEN`, o relatório mostra só o lado da folha e marca o Desk como `sem_leitura`.

Ações possíveis:

| Ação | Significado |
|---|---|
| `anexar` | O documento falta e a reserva está ativa. |
| `ja_arquivado` | Na folha há link; no Desk há cópia com checksum e sem problema registado. |
| `nao_arquivar` | Reserva cancelada: não se anexa nada novo, mas o que já existe fica guardado. |
| `desistiu` | Estado terminal na folha (`falhou_permanente`, `incompleto_checkin`). |
| `rever_ref` | Checklist com referência que não liga a nenhuma reserva. |
| `reserva_ausente` | Uma das fontes não conhece a referência. |
| `nao_suportado` | O Desk não guarda esse tipo de documento. |
| `nova_versao` | Reprocessamento com conteúdo diferente. O Desk versiona por checksum; o mesmo conteúdo nunca volta a ser anexado. |

## Leitura que falta no Desk (proposta)

O Desk ainda não tem nenhuma leitura que o robô possa consultar. Duas coisas a saber:

- O endpoint `POST /api/public/yescapa/documents`, que o robô usa para enviar PDFs, **não existe** no `main` do Desk (48ced9b). Por isso o envio de PDFs (`HAVEN_DOCUMENTS_ENABLED`) não pode ser ligado.
- O Desk obtém hoje os documentos assim: `documents_source` lê os *snapshots* das abas `Documentos`, `Reservas` e `Checklists` e o `jotform:Folha1`. A partir daí, `mirrorReservation` copia do Drive para o armazenamento privado (`haven_documents.mirrors`). Ou seja, **o arquivo do Desk ainda depende da folha e do Drive**.

### `POST /api/integracoes/documentos/consulta`

**Autorização**
- `Authorization: Bearer <DOCS_DESK_READ_TOKEN>`.
- É um token novo, só de leitura, diferente do token da Via Verde, do Yescapa e de todos os outros.
- Não usa a chave de serviço do Supabase.
- Recusa com 401 se faltar o token; com 503 se a integração estiver desligada.

**Pedido**

```json
{ "version": 1, "refs": ["3825132", "RD261202114442"] }
```

Até 60 referências por pedido. Cada referência é o ID da origem (Yescapa) ou o código/ID da reserva direta.

**Resposta 200**, só metadados. Não inclui PDFs, URLs assinados nem nomes ou contactos de clientes:

```json
{ "ok": true, "items": [{
  "ref": "3825132",
  "found": true,
  "external_id": "uuid de external_reservations",
  "status": "confirmed | cancelled | ...",
  "active": true,
  "linked": { "booking_code": "HN-2026-0003" },
  "documents": [{
    "kind": "Contrato | Seguro | Checklist | Formulário original",
    "checksum": "sha256",
    "mirrored_at": "...",
    "version": 1,
    "issue": null
  }],
  "index_complete": true
}]}
```

**Regras de ligação**
- A reserva liga-se pelo ID da origem (`external_reservations.external_booking_id`) ou pela ligação já registada (`bookings.external_provider/external_id`).
- **Nunca** por nome ou email.

## Testes (`tests/test_docs_desk_compare.py`, 22)

- **Importada ligada à direta (#3825132 ↔ HN-2026-0003).** Uma só reserva, sem duplicar pela direta. A ligação aparece no relatório. A fatura diverge porque o Desk não a guarda.
- **Cancelada.** Nenhum lado anexa. O que já existe fica preservado. Quando um lado diz cancelada e o outro ativa, a divergência é apontada.
- **Checklist com referência solta.** Nenhum lado anexa. Se o Desk ligar a referência e a folha não, a divergência é apontada.
- **Reprocessamento.** O mesmo PDF não volta a ser anexado. Conteúdo novo dá `nova_versao`, nunca substituição.
- **Leitura.** Sem configuração, sem TLS, com 403, com JSON inválido ou `ok:false`: dá `None`, sem levantar erro. O pedido leva só as referências, o Bearer e o User-Agent próprio.
- **Execução.** Desligada não lê nada. Ligada só lê e nunca escreve. Uma aba ilegível cancela sem erro.

## Como voltar atrás

- `DOCS_DESK_COMPARE` vazio ou diferente de `true` desliga a comparação. Não há estado a limpar.
- A folha, o Drive e o arquivador não foram alterados.
