"""Run isolated, noninteractive regression groups; never send desktop input."""
import argparse, json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GROUPS = """
asset_recovery audio_open_nonblocking background_seek_receipt bar_round_caps cached_assets cached_track_latency cdp_position_edges clock_config_geometry clock_pause_precision cold_pause_clock cold_pause_source collapse_transition console_seek_position continuous_corners_geometry continuous_corners_handoff continuous_corners_render_matrix contrast_cache cover_direction cover_gradient_families cover_gradient_fidelity cover_hue_regression cover_inset_layout cover_neutrals crash_logging expand_mask_and_collapse expand_visual_trajectory glass_desktop_sources glass_wgc glass_window_capture glass_window_composition island_host_regressions liquid_glass_transmission lyric_data_recovery lyric_drag_follow lyric_handover lyric_inner_outline lyric_local_contrast lyric_navigation_direction lyric_outline_gradient lyric_roll_bounds lyric_seek_sync lyric_single_transition lyric_switch_latency lyric_track_colors lyric_window ncm_boot no_loading_lyric normal_lyric_push palette_worker panel_cover_visibility panel_final_handoff panel_seek_precision panel_text_handoff pause_clock_cadence pause_lyric_hold pause_window_cycle paused_panel_frames playback_position_regression pure_music_schema quantized_position screen_recenter settings_component_regression settings_isolation_motion settings_visibility settings_wiring single_instance smoke_matrix song_instrumental_transition spectrum_fall state_lifetime_recovery state_track_notify topmost_lyric_spacing track_direction track_event_latency track_resume_regression translation_refresh uia_playback_window uia_progress visibility_recovery window_stack_regression
""".split()
GROUPS.extend(("clock_fade_duration", "client_compat", "settings_public", "lyric_modes", "lyric_offset_live", "windows_crash_isolation"))
EXTRA_GROUPS = {'lyric_bar_opacity', 'lyric_animation', 'lyric_interruptions', 'scaling', 'settings_storage', 'settings_grid', 'settings_visual_matrix', 'lyric_scroll'}

def main():
    (ROOT/'.devdata').mkdir(exist_ok=True)
    p=argparse.ArgumentParser()
    p.add_argument('--report',required=True,type=Path)
    p.add_argument('groups',nargs='*')
    args=p.parse_args()
    status=[]
    for name in args.groups or GROUPS:
        if name not in GROUPS and name not in EXTRA_GROUPS:
            p.error(f"{name} is outside the isolated release suites")
        path=ROOT/'tests'/('test_'+name+'.py')
        source=path.read_text('utf-8')
        cmd=[sys.executable,'-B','-X','utf8']
        if 'unittest.TestCase' in source and 'unittest.main(' not in source:
            cmd+=['-m','unittest','discover','-s','tests','-p',path.name,'-v']
        else: cmd.append(str(path))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
            env=dict(os.environ,NETEASEFLIGHT_HOME=home,QT_QPA_PLATFORM='offscreen',PYTHONPATH=os.pathsep.join([str(ROOT),str(ROOT/'tests')]),PYTHONIOENCODING='utf-8',PYTHONDONTWRITEBYTECODE='1')
            t=time.monotonic()
            try:
                proc=subprocess.run(cmd,cwd=ROOT,env=env,timeout=100,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
                output=proc.stdout.decode('utf8','replace')
                rc=proc.returncode
            except subprocess.TimeoutExpired as e:
                output=(e.stdout or b'').decode('utf8','replace'); rc='timeout'
            ok=rc==0 and '[失败]' not in output and ('unittest' not in cmd or 'Ran 0 tests' not in output)
            rec=dict(group=name,success=ok,exit_code=rc,seconds=round(time.monotonic()-t,2),log=output[-3500:])
            status.append(rec)
            args.report.parent.mkdir(exist_ok=True,parents=True)
            args.report.write_text(json.dumps(status,ensure_ascii=False,indent=2),'utf8')
            print(name,ok,flush=True)
    return int(not all(x['success'] for x in status))
if __name__=='__main__':sys.exit(main())
