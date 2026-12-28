# Portico

[English](README.md)

Portico は、ローカルのアプリや AI エージェントからの依頼を HTTP または CLI で受け取り、許可された操作だけを外部サービスに送るゲートウェイです。例えば、スクリプトに API キーを渡さなくても、チャットの生成や GitHub の Issue の読み取りができます。

## どんな人に向いているか

開発用のマシンや CI の管理者が、呼び出し元ごとに使えるサービスや操作を制限したい場合に向いています。インターネットに直接公開する使い方や、呼び出し側が URL や認証ヘッダーを自由に指定する使い方には向いていません。

## 安全のしくみと限界

- 呼び出し側は、`model` に公開 ID（「席」と呼びます）を指定します。席を選ぶと、使える操作、送信先、鍵の参照をまとめた実行経路（「レーン」と呼びます）が決まります。
- API のレーンは、それぞれ専用の OS アカウントで動きます。鍵ブリッジは、依頼の内容と接続元を照合してから、ワーカーに鍵を渡します。外部サービスの鍵が、入口や呼び出し側に渡ることはありません。
- ワーカーは、接続先が登録済みの条件に合っているかを TLS で確かめ、応答に鍵が混ざっていないかを検査します。OS による通信の制限は、レーンによって異なります。
- Portico は、root、配備したコード、鍵の保管元が信頼できることを前提にしています。これらが侵害された場合や、配備したコードが鍵を別の形に変えて漏らす場合は防げません。また、呼び出し側が自分で行う通信は制限しません。
- 許可した操作には、料金がかかるものやデータを書き込むものがあります。送信するデータと、外部サービス側で与える権限は、利用者が管理してください。

## 対応 OS と必要なもの

導入には、root 権限、専用の OS アカウント、導入前の検査を済ませた Python、使うサービスの認証情報が必要です。

通常の API レーンでは、保護したファイルから鍵を読み取る [file](adapters/file/) を使えます。設定の雛形を作るコマンドの `--source` も、どちらの OS でも `file` が既定です。Bitwarden などから鍵を取り出したい場合は、対応するアダプタを追加してください。

- **macOS**：python.org の署名済み Framework 版 Python 3.13 以上、launchd、Seatbelt、Swift 5.7 以上、コード署名ツールを使います。Homebrew 版 Python と企業プロキシには対応していません。対象の Mac でビルドし、[通信とログインの要件](setup/mac/README.md#prerequisites)も確認してください。
- **Linux**：x86_64、PID 1 の systemd、`systemd-analyze verify`、cgroup v2 の単一階層、nftables、seccomp、pidfd／`SO_PEERPIDFD`、Python 3.13.x、直接の HTTPS 接続が必要です。Landlock が有効で ABI 7 以上であることが必須で、通常は Linux 6.15 以上が必要です。WSL2 でも[各機能を確認](setup/linux/README.md#preflight-checks-on-the-target-machine)してください。ARM、systemd のない環境、HTTP プロキシ必須のネットワークには対応していません。

## プリセット

プリセットは、配備するレーンや専用サービスを選ぶための単位です。公開版には次の 7 つが入っています。導入するときに、お使いの環境で動くことを確認してください。

| フォルダ | できること |
| --- | --- |
| [anthropic](presets/anthropic/) | Claude の Messages API でチャットを生成します。 |
| [colab](presets/colab/) | Colab のセッションを管理し、コードの実行やファイルの転送を行います。 |
| [gemini](presets/gemini/) | 画像・動画・音声などを含む入力を Gemini に送ります。 |
| [github](presets/github/) | 指定したリポジトリで、Issue、プルリクエスト、Git などを操作します。 |
| [jev](presets/jev/) | 状態と質問を Jev API に送り、判定結果を受け取ります。 |
| [openai_compatible](presets/openai_compatible/) | OpenCode Go と OpenAI API にチャットの依頼を送ります。 |
| [openai_image](presets/openai_image/) | OpenAI API で画像を生成・編集し、予算を管理します。 |

`presets` で実装を選び、`accounts` には使うレーンだけを残します。例えば、`openai_compatible` では OpenAI と OpenCode Go の片方だけを使えます。`openai_image` は macOS・Linux のどちらでも同梱の `file` で使えます。

## フォルダ構成

| パス | 中身 |
| --- | --- |
| [portico/](portico/) | 本体です。HTTP と CLI の受付、共通の型、検査を担当します。 |
| [lanes/](lanes/) | レーンの登録と読み込み、API のレーンで共用する部品です。 |
| [runtime/](runtime/) | 配備後に動くコードです。鍵ブリッジ、デーモン、ワーカーの隔離が入っています。 |
| [setup/](setup/) | macOS と Linux での導入・更新・撤去に使います。 |
| [adapters/](adapters/) | 鍵の保管元につなぐアダプタです。`file` が入っています。 |
| [presets/](presets/) | プリセットごとのフォルダです。実装、ヘルプ、ツール、テストをまとめています。 |
| [clients/](clients/) | 呼び出し側で使うツールです。GitHub 用の `pgh` と、Codex・opencode・Pi の設定を生成するツールがあります。 |
| [docs/](docs/) | ドキュメントと[構成図](docs/diagram/README.ja.md)です。 |
| [tests/](tests/) | 複数のフォルダにまたがるテストです。 |
| `site/`、`tests/site/` | 利用者が自分のファイルを置く場所です。Portico のファイルは入っていません。 |

この構成には、3 つのねらいがあります。

- **鍵を扱うコードを確認しやすくする**：配備後に動き続けるコードを `runtime/` に、それを導入するコードを `setup/` に分けています。
- **サービスを 1 か所で追加・削除できるようにする**：プリセット固有のファイルは、そのプリセットのフォルダにまとめています。鍵の保管元は別のフォルダなので、保管元を変えてもプリセットを直す必要はありません。
- **更新を取り込むときの衝突を減らす**：自分のファイルは新しい名前で追加し、`site/` に登録します。詳しくは[カスタマイズと更新の取り込み](docs/customizing.md)をご覧ください。

## 試してみる

初めて導入するときは、[Linux の前提条件](setup/linux/README.md#prerequisites)または [macOS の前提条件](setup/mac/README.md#prerequisites)から順に進めてください。設定を作成する前に、承認済みのソースを root の管理下に置き、Python と入口のユーザーを確認します。

[プリセットの選び方](docs/operations.md#choosing-presets)を参考に、使うレーンと席だけを残してください。Linux の設定例を見るだけなら、確認済みのソースの直下で次のコマンドを実行できます。鍵の取得やインストールは行いません。

```sh
python3 -B -m setup.linux.settings template --enabled-only
```

導入が終わったら、入口を動かすユーザーで `PORTICO_ROOT` に配備先のディレクトリを設定します。次のコマンドを実行すると、自分が使える席と操作を確認できます。macOS でも Linux でも同じです。

```sh
printf '%s\n' '{"operation":"portico.list","model":"portico","input":{}}' \
  | "$PORTICO_ROOT/portico"
```

成功すると終了コードは 0 になり、JSON の `result.seats` に席の一覧が表示されます。一覧には、保留中の席も含まれます。

## ドキュメント

詳しいドキュメントは英語です。

- [CLI で席と操作を調べる](docs/discovery.md) · [HTTP と CLI の入力、上限、エラー](docs/contract.md)
- [設計と分離の前提](docs/architecture.md) · [レーンを追加する](docs/lane-api.md#add-your-own-lane) · [命名規則](docs/naming.md) · [用語集](docs/glossary.md)
- [カスタマイズと更新の取り込み](docs/customizing.md)
- [運用と疎通確認](docs/operations.md) · [macOS のビルドに使うもの](docs/mac-build-inputs.md)

## テスト

リポジトリの直下で実行します。OS や権限によって結果が変わるテストもあります。一時ディレクトリはパスが短く、ファイルを実行できる場所を選んでください。Linux では、一時ディレクトリをソースツリーの外に指定してください。

Linux：

```sh
TMPDIR=/tmp python3 -B -m unittest discover -t . -s . -p 'test_*.py'
```

macOS の `/tmp` は共用ディレクトリへのシンボリックリンクなので、ホームディレクトリ直下の短いパスを使います。

```sh
mkdir -p ~/.portico-test
TMPDIR="$HOME/.portico-test" python3 -B -m unittest discover -t . -s . -p 'test_*.py'
```

## 不具合の報告や提案

不具合の報告や改善の提案は、GitHub の Issue で受け付けています。日本語でも構いません。外部からのプルリクエストは受け付けていません。Issue には、鍵やトークンを書かないでください。

脆弱性は、Issue ではなく、[セキュリティポリシー](SECURITY.md)の手順に沿って非公開で報告してください。

## ライセンス

[Apache-2.0](LICENSE) · [NOTICE](NOTICE)
