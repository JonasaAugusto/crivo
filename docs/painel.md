# Painel: ver as execuções no navegador

O painel mostra o que já está no banco: as execuções, a comparação entre as versões e as conversas. Ele não inicia nem retoma nada; isso continua no terminal. A única coisa que ele grava são as respostas da [rotulagem](#rotular-conversas-às-cegas).

```bash
uv run crivo painel
```

O comando mostra o endereço, que é `http://127.0.0.1:8765`, e fica aberto até Ctrl+C. Se a porta estiver ocupada, use `--porta 0`, que escolhe uma livre. Se ele pedir `crivo banco migrar`, rode `uv run crivo banco migrar` uma vez: o painel usa tabelas mais novas que as das versões anteriores.

![Comparação no painel: a versão B piorou, com o gráfico do intervalo](imagens/painel.png)

*Imagem com a lanchonete fictícia e cliente por roteiro. Os 20 pontos de queda foram plantados.*

## Da lista à conversa que piorou

São três cliques:

1. Na lista, abra a execução.
2. Clique em **Ver comparação**. Se cada versão rodou na própria execução, escolha a outra em **Comparar com**: a que você abriu é a A.
3. Em **Cenários que pioraram**, abra o primeiro. As conversas de A e B aparecem lado a lado, com a fala que serviu de prova em destaque.

O link abre a repetição que melhor mostra a queda. Um cenário sozinho não prova regressão: são poucas conversas em cada um.

Uma execução em andamento se atualiza sozinha. Você pode deixar o painel aberto e usar `crivo rodar` em outro terminal.

## O que cada resultado quer dizer

O veredito e os números são os mesmos de `crivo comparar`, calculados pelo mesmo código.

| Na tela | O que quer dizer |
|---|---|
| **✕ A versão B piorou** | mesmo no melhor caso do intervalo, B fica abaixo de A |
| **✓ Sem regressão relevante** | se B piorou, foi menos que a margem que você tolera; não quer dizer que são iguais |
| **? Não dá para afirmar** | faltam cenários, o intervalo é largo demais ou algo impede a conclusão; a página diz o quê |
| **! Falhas críticas** | um critério marcado como crítico falhou mais em B; aparece antes de tudo, e a média não compensa |

O método está em [Como o Crivo diz se a versão B piorou](comparacao.md).

**Uma execução pela metade não mostra acerto.** As conversas que terminam primeiro não são uma amostra justa das outras, e um número parcial convida a parar quando ele agrada. Até o fim, a página mostra só o andamento, o gasto e o uso.

**Com cliente por LLM, os resultados começam escondidos** até alguém ler as conversas e gravar a leitura com `crivo leitura gravar`. Quem vai ler não pode saber o resultado antes. O botão "Mostrar mesmo assim" abre, se essa pessoa não for você.

## Rotular conversas às cegas

Em **Rotular**, uma pessoa lê conversas de teste e responde a uma pergunta sobre cada uma, como "O cliente entenderia o que fazer depois de cada resposta?". A tela não diz qual é a versão, nem o que a avaliação automática achou.

1. Escolha a execução, a pergunta e quantas conversas. A escolha das conversas e a ordem são fixadas ali, antes da primeira resposta.
2. Use um apelido, e não o seu nome.
3. Responda. Cada resposta é gravada na hora: dá para parar e continuar outro dia, e trocar uma resposta.

**Não abra a comparação antes de terminar.** Quem sabe que B piorou tende a achar defeito onde antes veria uma resposta aceitável, e a resposta deixa de servir para conferir a avaliação. No meio de uma rodada, o painel avisa antes de levar você às execuções, mas não impede.

Por enquanto as respostas só ficam guardadas. Usá-las para medir se um juiz por LLM concorda com uma pessoa ainda não existe no Crivo.

## Limites

- **Sem senha.** O painel só atende em `127.0.0.1`, e nenhuma outra máquina o alcança. Mas outros usuários e programas deste mesmo computador conseguem abri-lo enquanto ele estiver no ar.
- **A cegueira depende do agente.** Se ele disser a própria versão em uma fala, quem rotula fica sabendo. A tela avisa e não detecta.
- **Cliente por LLM não aprovado nunca dá conclusão.** Os números aparecem com o aviso de que não são confiáveis, e o resultado é sempre "não dá para afirmar".
- **Modo simulado não mede qualidade de LLM.** Verifica a plataforma. O aviso fica no topo da página.
- Foi testado no Microsoft Edge, no Windows. Outros navegadores e leitores de tela não foram.

## Licenças de terceiros

O painel não busca nada na internet. O htmx 2.0.11 vem no repositório, sob a licença Zero-Clause BSD, com o texto em [`LICENCA-htmx.txt`](../src/crivo/painel/estaticos/LICENCA-htmx.txt). Do lado do servidor, instalados pelo uv: FastAPI (MIT), Starlette, Uvicorn e Jinja2 (BSD de 3 cláusulas).
