"""Current scoped advice must not rewrite historical model or queue evidence."""
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_dashboard as dashboard
from scout_owner_note import write_indexed_note


class CurrentOwnerAdviceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        scout.initialize(self.root)
        self.packet = dict(name="original review", repo="public/project", question="Review",
                           sources=[dict(url="https://raw.githubusercontent.com/public/project/" + "a"*40 + "/module.py", text="source")])
        self.job = scout.enqueue(self.root, self.packet)
        self.analysis = dict(title="Original hypothesis", decision="lead")
        with closing(sqlite3.connect(self.root / "scout.sqlite")) as db:
            with db:
                db.execute("UPDATE jobs SET state='REVIEW',result=? WHERE id=?",
                           (json.dumps(dict(analysis=self.analysis)), self.job))
        self.inbox = dashboard.Inbox(self.root)
        self.note = dict(repo="public/project", prior_hypothesis="Original hypothesis",
                         source_url=self.packet["sources"][0]["url"],
                         reason="Later bounded native evidence, not engine qualification",
                         reopen_when="Inspect new source or a distinct supported caller",
                         evidence_url="https://github.com/public/project/pull/2")

    def test_current_note_changes_without_relabeling_or_rewriting_model(self):
        self.assertIsNone(self.inbox.detail(self.job)["current_owner_advice"])
        original = (self.root / "scout.sqlite").read_bytes()
        written = write_indexed_note(self.root, self.note)
        first = self.inbox.detail(self.job)
        self.assertEqual(first["current_owner_advice"]["items"][0]["reason"], self.note["reason"])
        updated = dict(self.note, reason="Newer owner evidence, still not a verdict")
        write_indexed_note(self.root, updated, expected_sha256=written["sha256"])
        second = self.inbox.detail(self.job)
        self.assertEqual(second["current_owner_advice"]["items"][0]["reason"], updated["reason"])
        for value in (first, second):
            self.assertEqual(value["packet"], self.packet)
            self.assertEqual(value["analysis"], self.analysis)
            self.assertEqual(value["job"]["state"], "REVIEW")
        self.assertEqual((self.root / "scout.sqlite").read_bytes(), original)

    def test_other_file_and_corrupt_optional_index_do_not_invent_advice(self):
        write_indexed_note(self.root, dict(self.note, source_url=self.note["source_url"].replace("module.py", "other.py")))
        self.assertIsNone(self.inbox.detail(self.job)["current_owner_advice"])
        index = self.root / "owner-source-notes.sqlite"
        index.write_bytes(b"not sqlite")
        self.assertIsNone(self.inbox.detail(self.job)["current_owner_advice"])
        self.assertEqual(index.read_bytes(), b"not sqlite")

    def test_state_poll_does_not_expand_advice_for_every_history_row(self):
        with patch.object(dashboard, "owner_deferral_context", side_effect=AssertionError("advice fanout")):
            self.assertEqual(self.inbox.state()["summary"]["counts"], {"REVIEW": 1})

    def test_real_http_detail_has_current_advice_and_unchanged_historical_state(self):
        write_indexed_note(self.root, self.note)
        server = dashboard.make_server(self.root, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/api/jobs/{self.job}", timeout=3) as response:
                self.assertEqual(response.status, 200)
                value = json.load(response)
            self.assertEqual(value["analysis"], self.analysis)
            self.assertEqual(value["job"]["state"], "REVIEW")
            self.assertEqual(value["current_owner_advice"]["items"][0]["reason"], self.note["reason"])
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=3)


@unittest.skipUnless(shutil.which("node"), "Node required for actual renderer and polling")
class CurrentOwnerAdviceRendererTests(unittest.TestCase):
    def run_js(self, script):
        result = subprocess.run([shutil.which("node"), "-"], input=script,
                                capture_output=True, text=True, encoding="utf8", timeout=10, check=True)
        return json.loads(result.stdout)

    def test_actual_renderer_is_bounded_text_only_and_clears_stale_content(self):
        page = dashboard.PAGE.read_text(encoding="utf8")
        renderer = "function renderOwnerAdvice" + page.split("  function renderOwnerAdvice", 1)[1].split("  function backendProgressLabel", 1)[0]
        harness = r'''
const panel={children:[],hidden:false,replaceChildren(...x){this.children=x},append(...x){this.children.push(...x)}};
function $(id){if(id!=='currentOwnerAdvice')throw Error(id);return panel;}
function node(tag,cls,text){return {tag,textContent:text||'',children:[],append(...x){this.children.push(...x)},set innerHTML(x){throw Error('unsafe HTML')}};}
function safeLink(url,label){return node('a','',label);}
function textOf(x){return [x.textContent||'',...(x.children||[]).map(textOf)].join('\n');}
'''
        exercise = r'''
const row={prior_hypothesis:'<img src=x onerror=x>',reason:'<script>x</script>',reopen_when:'r'.repeat(1000),evidence_url:'https://github.com/public/project/pull/1'};
renderOwnerAdvice({items:[row,row,row]});
const first={hidden:panel.hidden,text:textOf(panel),count:panel.children.length};
const cleared=[];for(const value of [null,{},[],{items:[null,{},false]}]){renderOwnerAdvice(value);cleared.push([panel.hidden,panel.children.length]);}
process.stdout.write(JSON.stringify({first,cleared}));
'''
        result = self.run_js(harness + renderer + exercise)
        self.assertFalse(result["first"]["hidden"])
        self.assertEqual(result["first"]["count"], 4)  # heading, scope, <=2 notes
        self.assertIn("<script>x</script>", result["first"]["text"])
        self.assertIn("可能属于不同问题", result["first"]["text"])
        self.assertNotIn("r" * 351, result["first"]["text"])
        self.assertEqual(result["cleared"], [[True, 0]] * 4)

    def test_unchanged_selected_job_refreshes_detail_only_after_advice_interval(self):
        page = dashboard.PAGE.read_text(encoding="utf8")
        refresh = "async function refresh()" + page.split("  async function refresh()", 1)[1].split("  function requestRefresh()", 1)[0]
        harness = r'''
let now=0;Date.now=()=>now;const document={hidden:false};
let state,selectedId='a'.repeat(24),timer,busy=false,refreshQueued=false,lastGoodAt,detailNeedsRefresh=false,detailObservedAt=0;
const job={id:selectedId,state:'REVIEW'};let detail={job};const calls=[];
const elements=new Map();function $(id){if(!elements.has(id))elements.set(id,{});return elements.get(id);}
function clearTimeout(){}function setTimeout(){return 1;}function setNotice(){}function renderOverview(){}function text(){}const time=String;
async function getJSON(path){calls.push(path);return path==='/api/state'?{jobs:[job]}:{job,current_owner_advice:null};}
function renderDetail(value){detail=value;detailObservedAt=Date.now();}
'''
        exercise = r'''
(async()=>{const counts=[];for(now of [0,29000,30000,31000]){calls.length=0;await refresh();counts.push(calls.filter(x=>x.startsWith('/api/jobs/')).length);}process.stdout.write(JSON.stringify(counts));})().catch(e=>{console.error(e);process.exit(1)});
'''
        self.assertEqual(self.run_js(harness + refresh + exercise), [0, 0, 1, 0])


if __name__ == "__main__":
    unittest.main()
