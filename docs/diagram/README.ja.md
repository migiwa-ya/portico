# Portico の構成図

[English](README.md)

## Port とアダプタ

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 6, "rankSpacing": 40, "padding": 5, "subGraphTitleMargin": {"top": 0, "bottom": 4}}}}%%
flowchart LR
  callers["<b>呼び出し側</b><br/>AI エージェントなど"]
  subgraph sources["保管元のアダプタ"]
    file
    ownStore["自分のアダプタ"]
  end
  subgraph core["Portico 本体"]
    subgraph inner[" "]
      entry["<b>入口</b><br/>HTTP と CLI"]
      daemon["<b>レーンのデーモン</b>"]
      store(["保管元 Port"])
      bridge["<b>鍵ブリッジ</b>"]
    end
    worker["<b>ワーカー</b><br/>依頼ごとに 1 つ"]
    chat(["チャット Port"])
    ops(["操作 Port"])
  end
  subgraph chatAdapters["チャットのアダプタ"]
    anthropic
    gemini
    openai_compatible
    ownChat["自分のアダプタ"]
  end
  services["<b>外部サービス</b>"]
  subgraph opAdapters["操作のアダプタ"]
    github
    colab
    openai_image
    jev
    ownOp["自分のアダプタ"]
  end

  callers --> entry --> daemon --> worker
  file & ownStore --> store --> bridge -->|鍵| worker
  worker <--> chat
  worker <===>|HTTPS| services
  worker <--> ops
  chat <--> anthropic & gemini & openai_compatible & ownChat
  ops <--> github & colab & openai_image & jev & ownOp

  classDef port fill:#287d4b,stroke:#287d4b,color:#ffffff
  classDef own stroke-dasharray:5 4
  class chat,ops,store port
  class ownChat,ownOp,ownStore own
  style inner fill:none,stroke:none
```

緑色の「Port」は、本体の境界にある受け口です。アダプタはここにつながります。1 つの Port に複数のアダプタをつなげます。アダプタは、サービスごとの形式や、鍵の取り出し方の違いを吸収するコードで、互いに独立しています。破線の箱は、自分で追加できるアダプタです。

| Port | つながるアダプタ | アダプタの役割 |
| --- | --- | --- |
| チャット、操作 | [presets](../../presets/) の各実装 | 共通の入力から各サービス向けの依頼を組み立て、応答を共通の結果に変換します |
| 保管元 | [adapters](../../adapters/) の各実装 | 保管場所から鍵を取り出します |

外部サービスとの通信は、本体が担当します。ワーカーは、アダプタが組み立てた依頼を登録済みの送信先と照合し、鍵を付けて送ります。その後、結果に鍵が混ざっていないかを検査します。

席、送信先、鍵の付け方は、アダプタとは別の `definition.json` に書きます。この設定は、本体の共通の検査とアダプタの検査の両方を受けます。送信先の URL を固定しているアダプタもあります。1 つのアダプタを複数の設定で使うこともでき、例えば `openai_compatible` は OpenAI 用と OpenCode Go 用の設定で使っています。

どのアダプタも、本体を変更せずに追加できます。チャットと操作のアダプタはワーカーが、保管元のアダプタは鍵ブリッジが読み込みます。チャットのアダプタは、HTTP の入口で依頼を検査するときにも使います。

## 依頼の流れ

```mermaid
sequenceDiagram
  autonumber
  participant C as 呼び出し側
  participant E as 入口<br/>（HTTP か CLI）
  participant D as レーンのデーモン
  participant W as ワーカー
  participant A as アダプタ
  participant B as 鍵ブリッジ
  participant S as 外部サービス
  C->>E: 依頼
  Note over E: モデルや操作から<br/>レーンを決める
  E->>D: 割当と入力
  D->>B: 依頼を登録する
  D->>W: ワーカーを起動する
  W->>A: 入力
  A-->>W: 相手の形式に組み立てた依頼
  W->>B: 鍵を請求する
  B-->>W: 鍵（一回だけ）
  W->>S: 鍵を付けて送る（HTTPS）
  S-->>W: 応答
  W->>A: 応答
  A-->>W: 読み取った結果
  Note over W: 結果に鍵が混ざって<br/>いないか検査する
  W-->>C: 検査を通った結果（デーモンと入口を経由）
```

これは基本の流れです。次の場合は、流れが少し変わります。

- 1 つの操作で何度も送受信する場合は、5・6 と 9〜12 を繰り返します。
- 鍵を使って短期のトークンを取得する方式では、9 の前にそのための通信が入ります。
- 鍵の種類によっては、11 の前に、アダプタが読み取る前の応答も検査します。
- Linux では Colab セッションと GitHub ジョブログの中継を個別に有効にできます。
- `portico.list` と `portico.help` には入口が答えるので、ワーカーは起動しません。

入口には HTTP と CLI の 2 つがあります。CLI から型付きの操作を実行すると、レーンのデーモンに直接届きます。CLI からのチャットは、HTTP の入口を通ります。

入口とワーカーは、別々の OS アカウントで動きます。デーモンとワーカーは、同じレーンのアカウントを使います。詳しくは、[レーンごとの分離](../architecture.md#isolation-by-lane)と[動作中の構成](../operations.md#running-components)をご覧ください。
