# Entrega Via Verde: folha VV_Passagens + Haven Desk

A mesma recolha alimenta dois destinos independentes:

- **Folha `VV_Passagens`**: continua como sempre.
- **Desk**: `POST /api/integracoes/via-verde` com fila durável própria.

A falha de um destino não impede o outro. O envio direto está **desligado por defeito**. Não mexe em cauções nem envia mensagens a clientes.

## Configuração (Railway)

| Variável | Valor |
|---|---|
| `VV_HAVEN_ENABLED` | `true` liga o envio direto; qualquer outro valor desliga-o (a folha continua). |
| `VV_HAVEN_URL` | `https://haven-nordis.workspace-de-5837.chatgpt.site/api/integracoes/via-verde` |
| `VV_HAVEN_TOKEN` | O mesmo valor de `VIA_VERDE_INGEST_SECRET` no Desk (43–128 caracteres base64url). Nunca o token Yescapa. |
| `VV_HAVEN_FROM` | Obrigatório, `AAAA-MM-DD`. Nada anterior a esta data é enviado, o que impede reimportar histórico. Sem ele, nada segue. |
| `VV_HAVEN_PLATES` | Obrigatório. Matrículas separadas por vírgulas (piloto: `CE-60-LH`) ou `todas` para a rotina normal. Vazio = nada é enviado. |

A fila (`via_verde_fila.json`), o registo do que já foi enviado (`via_verde_enviadas.json`) e a revisão (`via_verde_revisao.json`) ficam em `HAVEN_QUEUE_DIR`, obrigatoriamente dentro de `RAILWAY_VOLUME_MOUNT_PATH` (/data). São ficheiros separados da fila Yescapa.

## Regras

- **Login e URL.** São os de produção (`extratos-movimentos`, login AJAX; `Status=2` = OK). Uma recusa é erro, nunca "zero passagens".
- **Etapas por matrícula.** Sessão, filtro de matrícula, filtro de datas, botão Filtrar, paginação ("Ver mais", máx. 120) e tabela são confirmados um a um. Se uma etapa falhar, a matrícula fica *incompleta* e o log diz qual foi (`✗ etapa filtro_datas (CE-60-LH)`). O resultado do run passa a `error: incomplete capture`.
- **Cobertura completa.** Só é declarada ao Desk quando todas as matrículas do lote foram consultadas por inteiro e nada ficou em revisão.
- **Identidade.** A origem não mostra ID estável, por isso a identidade é `vv:` + sha256(matrícula, data, hora, local).
- **Mesmo minuto.** Duas passagens com a mesma matrícula, minuto e local não seguem para o Desk, que as fundiria numa só. Vão para revisão.
- **Valor alterado.** Uma passagem já enviada que volte com outro valor vai para revisão e não é reenviada. O Desk recusaria o lote inteiro.
- **Guardar antes de enviar.** O lote é guardado no volume antes do envio. Uma falha transitória (rede, 5xx, 409 `import_unconfirmed`) repete o **mesmo event_id**. Um 400/401 fica `fatal` na fila para análise.
- **Folha.** A chave passa a incluir a hora. Nunca altera `valor`, `incluir`, `notas` nem o lançamento manual. Valor diferente, linha antiga sem hora ou mesmo minuto com valores diferentes vão para a tab **`VV_Revisao`**. Repetições do mesmo minuto já conhecidas não são duplicadas.
- **Reenvio limitado ao piloto.** Antes de reenviar, a fila confere cada lote com `VV_HAVEN_PLATES` e `VV_HAVEN_FROM`, tanto nas linhas como na cobertura. Fica retido (estado `fora_piloto`, guardado para revisão, nunca enviado nem apagado) um lote com:
  - data anterior a `VV_HAVEN_FROM`;
  - outra matrícula;
  - cobertura mais larga.
  Com a lista vazia ou a data em falta não se reenvia nada. O log mostra o estado da fila (estados, matrículas, primeira data).
- **Recibo com zero passagens.** Confirma a ligação e a cobertura do período, não uma portagem.
- **Reservas.** O robô não associa passagens a reservas: isso é do Desk e da equipa.

## Ligar o piloto

1. No Railway: `VV_HAVEN_URL` (acima) e `VV_HAVEN_TOKEN` com o valor do Desk, colado diretamente no Railway e nunca por email ou chat.
2. Definir `VV_HAVEN_PLATES=<uma matrícula>` e `VV_HAVEN_FROM=<data de início da janela combinada>`.
3. Mudar `VV_HAVEN_ENABLED=true`.
4. No run seguinte das 9/12/15/18/21 h (Lisboa), o log deve mostrar `[vv-desk] lote guardado` e `recibo do Desk`. Confirmar em `/conexoes` e na reserva.
5. Reenvio: o run seguinte manda as mesmas passagens. O recibo deve dizer `novas=0` e o total da reserva não muda.

## Desligar só o envio direto

Mudar `VV_HAVEN_ENABLED=false` no Railway (ou apagar a variável). A folha `VV_Passagens` continua no run seguinte. O que estiver na fila fica guardado e retoma quando se voltar a ligar.

## Testes

`python -m pytest tests/test_via_verde_integration.py`: 39 testes isolados, sem rede, com o Desk e a folha simulados. Cobrem:

- duas passagens iguais em horas diferentes;
- reenvio sem duplicação;
- falha transitória com o mesmo event_id;
- colisão no mesmo minuto;
- mudança de valor;
- falha da folha e falha do Desk;
- falha de login, filtros, paginação e tabela;
- passagem sem reserva;
- piloto e histórico;
- folha vs Desk (matrícula, data/hora, local, valor);
- `incluir`/`notas` preservados;
- falha da Yescapa que não trava a Via Verde.
