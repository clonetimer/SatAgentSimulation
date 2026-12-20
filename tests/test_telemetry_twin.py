"""Observer and independent V3 entry point."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "sat_sim" / "web"


def test_twin_is_isolated_and_packaged():
    build = (ROOT / "scripts/lite_workbench/build.py").read_text(encoding="utf-8")
    for name in ("telemetry-twin.js", "telemetry-twin-view.js", "telemetry-twin.css",
                 "workbench-v3.html", "workbench-v3.js", "workbench-v3.css"):
        assert (WEB / name).is_file() and f'"{name}"' in build
    for page in ("workbench-v2.html", "lite-archive.html", "index.html", "live-object-view.js", "archive-replay.js"):
        html = (WEB / page).read_text(encoding="utf-8")
        assert "telemetry-twin" not in html and "TelemetryTwin" not in html
    assert "workbench-v3.html" in (WEB / "workbench-v2.html").read_text(encoding="utf-8")


def run_node(test):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for telemetry observer")
    prelude = """
      const assert = require('node:assert/strict');
      require('./telemetry-twin.js');
      const {available,source,parse,track} = TelemetryTwin;
      const [temp,soc] = available(['thermal.battery_temp_c','eps.battery_soc']);
      const frame = (t, value, sequence=t) => ({t, sequence, values:{[temp.key]:value}});
    """
    subprocess.run([node, "-"], input=prelude + test, cwd=WEB, encoding="utf-8", check=True)


def test_import_units_quality_streams_and_quoted_vectors():
    run_node(r"""
      const csv='\uFEFFtime_s,vec,eps.battery_soc\r\n0,"[1,2]",0.51\r\n1,"a""b",0.54';
      assert.deepEqual(parse(csv,soc).data,[{t:0,y:51},{t:1,y:54}]);
      assert.deepEqual(parse('time_s,value\n0,51\n1,54',soc).data,parse(csv,soc).data);
      const frameText=JSON.stringify({sim_time_s:0,quality:'GOOD',values:{[soc.key]:.51}});
      assert.deepEqual(parse(frameText+'\n{"sim_time_s":1,"quality":"MISSING"}',soc),
        {data:[{t:0,y:51}],skipped:1});
      for(const bad of ['0,NaN','1,3\n1,4','1,3\n0,4','0,101','2,','0,"3','0,3,4']){
        assert.throws(()=>parse('time_s,value\n'+bad,soc));
      }
      assert.throws(()=>parse(csv,temp));
      assert.throws(()=>parse('{"time_s":0,"value":false}',temp));
      assert.throws(()=>parse('time_s,eps.battery_soc\n0,75',soc));
      assert.equal(source([{fields:['unknown']}]),null);
      const stream={fields:[temp.key,soc.key]};
      assert.equal(source([{fields:[soc.key]},stream]).stream,stream);
    """)


def test_causal_update_then_held_out_forecast_does_not_use_future_samples():
    run_node("""
      const frames=[frame(0,10),frame(1,11),frame(2,12),frame(3,13)];
      const original=JSON.stringify(frames);
      const obs=[{t:0,y:12},{t:1,y:13},{t:2,y:14},{t:3,y:15}];
      const first=track(frames,temp,obs,.5,1);
      assert.deepEqual(first.rows.map(r=>r.estimate),[11,12.5,13.5,14.5]);
      assert.equal(first.count,2);
      assert.equal(first.baseRmse,2);
      assert.equal(first.predictionRmse,.5);
      obs[2].y=50;
      const changed=track(frames,temp,obs,.5,1);
      assert.deepEqual(first.rows.map(r=>r.estimate),changed.rows.map(r=>r.estimate));
      assert.ok(changed.predictionRmse>first.predictionRmse);
      const online=track(frames,temp,obs,.5);
      assert.equal(online.matches[2].prediction,13.5);
      assert.equal(online.count,3);
      assert.equal(JSON.stringify(frames),original);
      const shifted=track(frames.slice(1),temp,obs,.5,Infinity,online.rows[0]);
      assert.deepEqual(shifted.rows,online.rows.slice(1));
    """)


def test_off_grid_observations_gaps_and_missing_frames():
    run_node("""
      const frames=[frame(0,10),frame(1,12),frame(3,16),frame(4,null),frame(5,20)];
      const obs=[{t:.5,y:13},{t:2,y:28},{t:4,y:44},{t:7,y:30}];
      const result=track(frames,temp,obs,.5);
      assert.deepEqual(result.rows.map(r=>r.estimate),[null,13,null,null,null]);
      assert.equal(result.matches.length,1);
      assert.equal(result.matches[0].base,11);
      assert.equal(result.predictionRmse,null);
      assert.equal(track(frames,temp,[],.5).rows[0].estimate,null);
    """)
