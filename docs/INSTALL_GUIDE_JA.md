# インストール・更新・復元・アンインストール

## 新規導入

新しい環境は予備microSDまたは別のRaspberry Piに用意します。Debian 12 arm64のデスクトップを起動し、一般ユーザーでログインします。配布元が提示したZIPのSHA256を照合した後、新しいフォルダーに展開します。以下は展開したアプリのルートで実行してください。既に導入済みのOSパッケージはそのまま利用できます。

```sh
sudo apt update
sudo apt install python3 python3-venv python3-tk unzip
export UTR_LOGGER_VENV="$HOME/.local/venvs/takaya-uhf-0.1.0"
python3 -m venv "$UTR_LOGGER_VENV"
"$UTR_LOGGER_VENV/bin/python" -m pip install --require-hashes --only-binary=:all: -r requirements.txt
"$UTR_LOGGER_VENV/bin/python" -m pip check
sh tools/run.sh --check
"$UTR_LOGGER_VENV/bin/python" -B tools/offline_check.py
sh tools/run.sh --preview USM02
```

別端末で実行する場合は環境変数を再設定します。Tkウィンドウを開けるデスクトップから起動します。GUIの確認には日本語が表示できるデスクトップフォントを使用してください。`--check` は4CH・8CHの合成画面とRAMの現在値表示を検査します。`offline_check.py` は機器未接続で設定の取得、両方式の合成通信・停止・保存を確認します。起動用ショートカットが必要な場合は、環境変数を設定し `sh tools/run.sh` を呼び出す利用者用スクリプトを作り、デスクトップ環境のランチャーに登録します。

## 最初のCSVを保存

展開先で次のコマンドを実行します。出力先は未作成のフォルダーを指定してください。

~~~sh
"$UTR_LOGGER_VENV/bin/python" -B tools/offline_check.py --output "$HOME/takaya-uhf-sample"
~~~

ファイルマネージャーでホームフォルダーの takaya-uhf-sample を開き、inventory.csv を確認します。TAG行の値は合成例です。機器の登録や接続前に、出力先と列を確認できます。実機で最初のCSVを保存する流れは次の機器登録と実行を参照してください。

## 機器登録と実行

WindowsのUTRRWManagerで、リーダライタのIDが00hであることを確認します。リーダライタのIDとアンテナID出力は別の設定です。使用する方式ごとに接続アンテナ、出力、周波数、周波数のスキャンモード、マスク処理を設定し、読取りを確認してください。その後、コマンドモードへ戻してRF送信信号OFFを確認し、UTRRWManagerを切断して、登録した機器をPiへ接続します。起動後は［接続確認］を実行し、各RAMタブの現在値をUTRRWManagerで確認した値と照合します。周波数の現在チャンネルは取得時点の値です。設定に不整合や不明点がある場合は機器管理者に確認してください。

1. 管理者が使用する一般ユーザーにシリアルへのアクセス権を設定します。Debianの標準的なUSBシリアルでは `sudo usermod -aG dialout "$USER"` を実行し、ログインし直します。デバイスの実際の所属グループと権限は `ls -l` で照合します。
2. 管理者がUSB変換器のVID・PID（10進数）、USBシリアル番号、読取り済みのROM文字列を確認します。初期セットアップでUSB情報だけを一覧にする場合は `"$UTR_LOGGER_VENV/bin/python" -m serial.tools.list_ports -v` を使います。ROMは管理者が機器の管理手順で確認した値を使います。
3. `umask 077` を設定し、アプリ外の専用設定ディレクトリに `config/registration.example.json` をコピーします。すべての値を登録対象の値に置換し、`chmod 600` を適用します。登録ファイルとログを共有領域には置かないでください。
4. 専用アカウントで `"$UTR_LOGGER_VENV/bin/python" -B tools/init_state.py` を初回だけ実行します。初期化は既存の状態を上書きしません。起動例は次のとおりです。

```sh
sh tools/run.sh --registration "$HOME/.config/takaya-uhf/registration.json" \
  --output "$HOME/.local/share/takaya-uhf/runs"
```

起動後に［接続確認］を押し、「アンテナの接続OK」のアンテナを選択します。読み取り方式と記録方式を選び、初回はタグを読取り範囲に置いて［読取り開始］を押します。終了表示と保存先のフォルダー名を確認し、出力パスの下に作られたそのフォルダーの inventory.csv を開きます。TAG行の有無と読取りの完了状態を確認します。CSVの詳細は[操作説明書](USER_GUIDE_JA.md#結果と停止)に記載しています。

## 8CHの追加登録

8CHでUHF 連続インベントリモードを運転する場合、管理者が承認したROMとアンテナ構成を確認し、登録ファイルに `eight_channel` を追加します。次はUTR-SUN02V-8CH向けの構造例です。

```json
{
  "external_counts": [null, 3, 0, 0, 0, 0, 0, 0],
  "confirmed_external": [32, 33]
}
```

このオブジェクトを `eight_channel` の値に設定します。`external_counts` は筐体のANT1～8順で、`null` は直結、0は不使用、1～32は外部ユニット内の接続数です。`confirmed_external` は現物確認済みの外部アンテナの通信番号だけを登録します。例では筐体ANT2の外部ANT1・2を登録し、外部ANT3は未確認のままです。UTR-SUN02-8CHでは `null` または0だけを使用し、`confirmed_external` は空にします。8CH情報がない場合は筐体側の接続状態と構成未登録を表示し、アンテナ選択と運転を無効にします。

## 更新・復元・アンインストール

- **更新**　停止・保存を確認し、現在のZIPとSHA256、アプリフォルダー、依存の固定一覧、登録情報、運転保留・記録を保全します。新版本体とvenvを別フォルダーへ導入し、`--check` と合成画面を確認してから起動先を切り替えます。
- **復元**　承認済みの旧版ZIPを新規領域に展開し、旧版の依存を別venvで再取得します。保全した登録情報を権限0600で復元し、起動先と `--check` を確認します。現行の運転保留記録は維持し、古いREADY状態を上書きしません。HOLD時は[安全上の注意](SAFETY_LIMITATIONS_JA.md)に従います。
- **アンインストール**　停止・保存後、アプリのランチャーを解除し、アプリフォルダーと専用venvを退避または削除します。登録情報、運転保留用ディレクトリ、記録は利用者の管理基準に従い保全します。他のアプリと共有するOSパッケージや排他ファイルは保全します。

