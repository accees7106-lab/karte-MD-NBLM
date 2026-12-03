// ノートPC のワーカーの再開（カルテの画面のボタンから）
//   POST  inbox ブランチに worker/restart.json を置く。ノートPC の watchdog.ps1（5分ごと）が見つけたら、
//         ワーカーだけを再起動して依頼を消す。依頼が残っているかどうかは GET /api/jobs の restart で分かる。
// ここからノートPC を直接操作することはできない（電源が切れている・ネットが無いときは、つながるまで依頼が残るだけ）。
const store = require('./_store');
const { route } = require('./_lib');

module.exports = route({
  POST: () => store.requestRestart(),
});
