# TAKAYA UHF RFID Logger

タカヤ製UHF帯RFIDリーダライタの読み取りと記録を学ぶための無償・無保証のソース付きサンプルです。リリースは **v0.1.0** です。

| ROM識別部 | 機種 | 表示 | この版の操作範囲 |
|---|---|---|---|
| USM02 | UTR-SUN02-4CH | ANT0～3 | 登録ROMと実機の応答を照合し、コマンドモードとUHF 連続インベントリモードを使用 |
| USM06 | UTR-SUN02V-8CH | ANT1～8、外部ANT | UHF 連続インベントリモードでの読取りと記録。直結／外部ユニットの構成登録と利用者環境での確認が必要。 |
| USM08 | UTR-SUN02-8CH | ANT1～8 | UHF 連続インベントリモードでの読取りと記録。直結構成の登録と利用者環境での確認が必要。 |

利用環境はRaspberry Pi 5、Debian GNU/Linux 12 arm64のデスクトップ、Python 3.11、Tk 8.6、pySerial 3.5、USBシリアル115200bps・8N1です。WindowsのUTRRWManagerでリーダライタを事前設定し、動作確認を済ませてください。運転には管理者による機器登録と構成の確認が必要です。8CHは構成未登録の状態では読取り不可です。8CHの運転は対象の機器と接続形態を管理者が確認した後に限ります。8CHのコマンドモードは元の使用アンテナ番号を確認できないため使用できません。

## はじめて使う

1. [導入手順](docs/INSTALL_GUIDE_JA.md#新規導入)でZIPを展開し、専用venvを作成します。
2. [最初のCSVを保存](docs/INSTALL_GUIDE_JA.md#最初のcsvを保存)のコマンドで、機器を使わず合成CSVを開けます。
3. 実機で使用する場合は、[機器登録と実行](docs/INSTALL_GUIDE_JA.md#機器登録と実行)と[操作説明書](docs/USER_GUIDE_JA.md#読取り)に沿って、接続、読み取り、停止・CSV保存を確認します。

［接続確認］でROM、リーダライタ動作モード、全ポートの接続状態と両RAMの現在値を表示します。読取り開始前に接続を再確認するのは選択したアンテナです。併せて運転に関わる設定を再取得し、差分があれば再確認を求めます。周波数、マスクなどは参照専用です。運転時にアンテナと共通送信出力を指定でき、必要なRAMの一時変更は終了時に復元して読戻します。FLASHおよびRFタグへの書込みは実行できません。

配布時は[リリースページ](https://github.com/TamaruNorio/TAKAYA_UHF_RFID_Logger_RaspberryPi/releases)に示される版とZIPのSHA256を照合してください。

- [操作説明書](docs/USER_GUIDE_JA.md)
- [導入・更新・復元・アンインストール](docs/INSTALL_GUIDE_JA.md)
- [開発者向け技術ガイド](docs/TECHNICAL_GUIDE_JA.md)
- [安全上の注意と利用範囲](docs/SAFETY_LIMITATIONS_JA.md)
- [利用条件・免責事項](docs/TERMS_OF_USE_JA.md)

