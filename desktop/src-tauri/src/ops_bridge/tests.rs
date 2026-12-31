/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

use super::*;
use std::{
    fs,
    path::{Path, PathBuf},
    sync::mpsc,
};

// A fork in another test can inherit a writable helper until exec closes the
// descriptor. Linux rejects execution of that helper with ETXTBSY in the meantime.
// Spawns can overlap each other, but must not overlap writes to executables.
#[cfg(target_os = "linux")]
pub(super) static HELPER_ACCESS: std::sync::RwLock<()> = std::sync::RwLock::new(());

fn fixture_dir() -> tempfile::TempDir {
    #[cfg(target_os = "macos")]
    return tempfile::Builder::new()
        .prefix("ops-bridge-")
        .tempdir_in("/private/tmp")
        .unwrap();
    #[cfg(not(target_os = "macos"))]
    tempfile::Builder::new()
        .prefix("ops-bridge-")
        .tempdir()
        .unwrap()
}
#[cfg(unix)]
fn executable(path: &Path, bytes: &[u8]) {
    use std::os::unix::fs::PermissionsExt;
    #[cfg(target_os = "linux")]
    let _write = HELPER_ACCESS.write().unwrap();
    fs::write(path, bytes).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
}
fn private(path: &Path) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(
            path,
            fs::Permissions::from_mode(if path.is_dir() { 0o700 } else { 0o600 }),
        )
        .unwrap();
    }
}
// A new executable script per fixture can take several seconds to launch
// concurrently on macOS, before Python even receives the test request.
// Share only the immutable helper inode. Each test retains its own paths,
// pin, working directory, subprocesses and deadline.
#[cfg(target_os = "macos")]
fn fixture_runtime() -> Arc<tempfile::TempDir> {
    use std::sync::Weak;
    static RUNTIME: Mutex<Weak<tempfile::TempDir>> = Mutex::new(Weak::new());
    let mut runtime = RUNTIME.lock().unwrap();
    if let Some(dir) = runtime.upgrade() {
        return dir;
    }
    let dir = Arc::new(fixture_dir());
    let helper = dir.path().join("helper");
    executable(&helper, HELPER.as_bytes());
    *runtime = Arc::downgrade(&dir);
    dir
}

struct Fixture {
    #[cfg(target_os = "macos")]
    _runtime: Arc<tempfile::TempDir>,
    _dir: tempfile::TempDir,
    resources: PathBuf,
    local: PathBuf,
    home: PathBuf,
    support: PathBuf,
}
impl Fixture {
    fn new() -> Self {
        let dir = fixture_dir();
        let root = dir.path();
        let resources = root.join("resources");
        let local = root.join("local");
        let home = root.join("home");
        let support = local.join("PowerContext/Ops");
        for d in [&resources, &home, &support.join("bundle/runtime")] {
            fs::create_dir_all(d).unwrap();
        }
        private(&support);
        let helper = support.join("bundle/runtime/helper");
        #[cfg(target_os = "macos")]
        let runtime = fixture_runtime();
        #[cfg(target_os = "macos")]
        fs::hard_link(runtime.path().join("helper"), &helper).unwrap();
        #[cfg(not(target_os = "macos"))]
        executable(&helper, HELPER.as_bytes());
        fs::write(support.join("bundle/entry.py"), b"# synthetic test entry\n").unwrap();
        let files = ["runtime/helper", "entry.py"]
            .map(|p| {
                (
                    p.to_owned(),
                    trust::sha256(&fs::read(support.join("bundle").join(p)).unwrap()),
                )
            })
            .into_iter()
            .collect::<std::collections::BTreeMap<_, _>>();
        let size = files
            .keys()
            .map(|p| fs::metadata(support.join("bundle").join(p)).unwrap().len())
            .sum::<u64>();
        let platform = if cfg!(windows) {
            "win32"
        } else if cfg!(target_os = "macos") {
            "darwin"
        } else {
            "linux"
        };
        let manifest = json!({"format_version":1,"python_version":"3.12.15","platform":platform,"architecture":std::env::consts::ARCH,"python_relative":"runtime/helper","arguments":["-I","-S","-B","entry.py"],"requirements_sha256":"a".repeat(64),"installed_bytes":size,"files_sha256":files});
        let bytes = serde_json::to_vec(&manifest).unwrap();
        fs::write(support.join("bundle/bundle.json"), &bytes).unwrap();
        fs::write(resources.join("ops-provision.json"),serde_json::to_vec(&json!({"format_version":1,"bundle_manifest_sha256":trust::sha256(&bytes),"binding_mode":"target_file"})).unwrap()).unwrap();
        fs::write(support.join("target.json"),serde_json::to_vec(&json!({"format_version":1,"target_id":"test-server","python_executable":home.join("missing-server-python"),"package_version":"1.0.0","env_file":home.join("missing.env"),"configuration_owned":true})).unwrap()).unwrap();
        private(&support.join("target.json"));
        Self {
            _dir: dir,
            #[cfg(target_os = "macos")]
            _runtime: runtime,
            resources,
            local,
            home,
            support,
        }
    }
    fn host(&self) -> OpsHost {
        OpsHost::new(
            Some(self.resources.clone()),
            Some(self.local.clone()),
            Some(self.home.clone()),
        )
    }
    fn approve(&self, host: &OpsHost) -> OpsApprovalInput {
        let reply = host
            .preflight(OpsPreflightInput {
                operation: OpsOperation::RemoveRegistration,
                options: OpsOptions::default(),
                resume: None,
                setup: None,
                previous_operation_id: None,
            })
            .unwrap();
        let a = reply.approval.unwrap_or_else(|| {
            panic!(
                "expected preflight approval, bridge error: {:?}",
                reply.bridge_error
            )
        });
        OpsApprovalInput {
            approval_id: a.approval_id,
            plan_id: a.plan_id,
        }
    }
    fn behavior(&self, value: &str) {
        fs::write(self.support.join("behavior"), value).unwrap();
    }
}
const HELPER: &str = r#"#!/usr/bin/python3
import sys,json,hashlib,time,pathlib,os
root=pathlib.Path(__file__).resolve().parents[2]
request=json.loads(sys.stdin.readline())
def emit(**fields):
 print(json.dumps(dict(protocol_version=1,request_id=request['request_id'],type='result',**fields),sort_keys=True,separators=(',',':')),flush=True)
def digest(v): return hashlib.sha256(json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
components=dict(support='supported',registration='not_installed',definition='unknown',manager_ownership='not_loaded',manager='inactive',liveness='unreachable',readiness='not_probed',endpoint=None,maintenance=None,resources='missing_executable',configuration='missing_or_invalid')
action=request['action']
behavior=(root/'behavior').read_text() if (root/'behavior').exists() else ''
if behavior in ('owned','replaced'):
 components.update(registration='installed',definition='current',manager_ownership='owned' if behavior=='owned' else 'foreign',manager='active',liveness='live',resources='present',configuration='valid',endpoint='http://127.0.0.1:8000',installation_id='personal-a',resource_id='resource-a',resource_digest='1a41e4f4b604815d6b6ed2a76679786a1f5795aed2549542aeeb643094f12c7e')
if action=='agent_discover':
 assert sys.argv[-1]=='--host-only' and '--target-file' not in sys.argv
 assert request['protocol_version']==2 and request['hosts']==['codex','minimax']
 with (pathlib.Path.cwd()/'reads').open('a') as out: print(request['refresh_host_versions'],file=out)
 if behavior=='slow': time.sleep(15)
 print(json.dumps(dict(protocol_version=2,request_id=request['request_id'],type='result',outcome='succeeded',schema_version=1,hosts=[],other_configurations=[])))
elif action=='agent_verify':
 assert sys.argv[-1]=='--host-only' and '--target-file' not in sys.argv
 assert request['protocol_version']==2 and request['host_id']=='codex'
 assert request['options']==dict(probe_native_mcp=True,probe_server=True)
 assert set(request)=={'protocol_version','action','request_id','host_id','instance_ref','endpoint_digest','options'}
 assert len(request['endpoint_digest'])==64 and set(request['endpoint_digest'])<=set('0123456789abcdef')
 if request['endpoint_digest']!=hashlib.sha256(b'https://service.example/Team-a').hexdigest():
  print(json.dumps(dict(protocol_version=2,request_id=request['request_id'],type='result',outcome='rejected',error=dict(code='instance_changed'))))
  sys.exit(1)
 (root/'verifying').write_text(str(os.getpid()))
 if behavior=='slow':
  try: time.sleep(30)
  finally: (root/'stopped').write_text('done')
 rows=[dict(id=i,status='ok',code=c) for i,c in [('host_binary','host_found'),('plugin','plugin_installed'),('plugin_enabled','plugin_enabled'),('mcp_configuration','mcp_configured'),('authorization','no_credential'),('mcp_tools','tools_discovered'),('server_liveness','server_live'),('mcp_access','mcp_anonymous')]]
 rows[5]['count']=63
 if behavior=='raw': rows[5]['stdout']='private'
 if behavior=='malformed': rows[1]['code']='private'
 if behavior=='missing': rows.pop()
 if behavior=='wrong_auth': rows[-1]['code']='mcp_authorized'
 if behavior=='configured': rows[4]['code']='credential_configured'
 if behavior=='accepted':
  rows[4]['code']='credential_configured'
  rows[-1]['code']='mcp_authorized'
 if behavior=='private_header': rows[-1]['authorization']='secret'
 diagnostic=None
 if behavior in ('mcp_unauthorized','mcp_forbidden','mcp_unverified'):
  rows[4]['code']='credential_configured'
  rows[-1].update(code=behavior,status='failed')
  if behavior=='mcp_unauthorized':
   rows[5]=dict(id='mcp_tools',status='failed',code='native_failed')
  diagnostic=behavior
 if behavior=='offline':
  rows.pop()
  rows[-1].update(code='server_unavailable',status='failed')
  diagnostic='server_unavailable'
 print(json.dumps(dict(protocol_version=2,request_id=request['request_id'],type='result',outcome='succeeded',host_id='codex',instance_ref='a'*64 if behavior=='stale' else request['instance_ref'],host_version='0.174.0',plugin_version='1.1.0',verification_status='failed' if diagnostic else 'verified',checks=rows,diagnostic_code=diagnostic,repairable=False,repair_codes=[])))
elif action=='inspect':
 emit(outcome='succeeded',components=components)
elif action=='config_validate':
 emit(outcome='rejected',error=dict(code='configuration_invalid'));sys.exit(1)
elif action=='model_status':
 ms_file=root/'models_state.json'
 st_file=root/'agent-model-staging.json'
 state=json.loads(ms_file.read_text()) if ms_file.exists() else {}
 def cap(k):
  v=state.get(k)
  return v if v else dict(configured=False,protocol=None,model=None,model_id=None,endpoint=None,has_credential=False,dimension=None,profile_id=None)
 staging=dict(path=str(st_file),generation=None,embedding=None,error=None)
 if st_file.exists():
  raw=json.loads(st_file.read_text())
  if any('api_key' in str(v) or 'sk-' in str(v) for v in raw.values()):
   staging['error']='credential_exposed_in_staging'
  else:
   for k in ('generation','embedding'):
    if k in raw:staging[k]=dict(protocol=raw[k].get('protocol','openai_chat'),endpoint=raw[k]['endpoint'],model=raw[k]['model'],dimension=raw[k].get('dimension'))
 g,e=cap('generation'),cap('embedding')
 g['revision']=digest(g)
 e['revision']=digest(e)
 emit(outcome='succeeded',models=dict(generation=g,embedding=e,revision=digest(dict(g=g,e=e,s=staging)),staging=staging))
elif action=='model_check':
 cap=request.get('capability')
 secrets=request.get('secrets') or {}
 if request.get('use_env_credential'):
  ms_file=root/'models_state.json'
  state=json.loads(ms_file.read_text()) if ms_file.exists() else {}
  current=(state.get(cap) or {}).get('endpoint')
  if not current or current.rstrip('/')!=str(request.get('endpoint') or '').rstrip('/'):
   emit(outcome='rejected',error=dict(code='credential_missing'));sys.exit(0)
 if behavior=='reject_key' or secrets.get('api_key')=='bad-key':
  emit(outcome='rejected',error=dict(code='credential_rejected'));sys.exit(0)
 if behavior=='model_unsupported' and request.get('model'):
  emit(outcome='rejected',error=dict(code='model_unsupported'));sys.exit(0)
 models=['qwen-plus','qwen-max'] if cap=='generation' else ['text-embedding-3-small']
 emit(outcome='succeeded',model_check=dict(available_models=models,models_listing_supported=True,model_validated=bool(request.get('model')),detected_dimension=4 if cap=='embedding' else None,send_dimensions=True if cap=='embedding' else None))
elif action=='preflight':
 target=json.loads(pathlib.Path(sys.argv[sys.argv.index('--target-file')+1]).read_text());target.pop('format_version')
 p=dict(protocol_version=1,target_id=target['target_id'],binding_id=digest(target),operation=request['operation'],options=request['options'],before='b'*64,effects=dict(may_start=False,preserves_data=True),target_summary={k:target[k] for k in ('python_executable','package_version','env_file')})
 p['target_summary'].update(endpoint=None,data_dir=None,start_on_login=True);p['plan_id']=digest(p);emit(outcome='succeeded',plan=p)
else:
 op=request['operation_id'];file=root/(op+'.test-result.json');cancel=root/(op+'.test-cancel')
 def save(value):
  temporary=file.with_suffix('.tmp');temporary.write_text(json.dumps(value));os.replace(temporary,file)
 def status(result=None,attempt=1):
  return dict(operation_id=op,attempt=attempt,phase='finished' if result else 'executing',executor=dict(pid=os.getpid(),observation='not_confirmed_exited'),execution_state='finished' if result else 'unknown',outcome=result['outcome'] if result else 'pending',cancel_requested=cancel.exists(),result=result,observation=components,history=[dict(attempt=n,outcome=None if n<attempt else (result['outcome'] if result else None)) for n in range(1,attempt+1)],recovery_actions=[] if result else ['inspect','preflight'])
 if action in ('apply','resume'):
  n=request.get('expected_attempt',0)+1;save(status(attempt=n))
  if behavior=='broken_progress':
   reader,writer=os.pipe();os.close(reader);os.dup2(writer,1);os.close(writer)
  try:
   print(json.dumps(dict(protocol_version=1,request_id=request['request_id'],type='accepted',operation_id=op,attempt=n)),flush=True)
   print(json.dumps(dict(protocol_version=1,request_id=request['request_id'],type='progress',operation_id=op,attempt=n,sequence=1,phase='service')),flush=True)
  except BrokenPipeError:
   result=dict(outcome='failed',error=dict(code='progress_unavailable'))
  else:
   if behavior in ('await_cancel','await_release'):
    signal=cancel if behavior=='await_cancel' else root/(op+'.test-release')
    deadline=time.monotonic()+10
    while not signal.exists() and time.monotonic()<deadline:time.sleep(0.01)
    assert signal.exists(), 'test synchronization timed out'
   else:time.sleep(0.4 if behavior!='slow' else 0.9)
   result=dict(outcome='cancelled' if cancel.exists() else 'succeeded',components=components)
   opts=(request.get('plan') or {}).get('options') or {}
   if behavior=='activation_failed_restored':
    result=dict(outcome='failed',error=dict(code='activation_failed_restored'))
   elif behavior=='operation_failure':
    result=dict(outcome='failed',error=dict(code='operation_failed'))
   elif 'generation_model' in opts or 'embedding_model' in opts:
    ms_file=root/'models_state.json'
    st=json.loads(ms_file.read_text()) if ms_file.exists() else {}
    if 'generation_model' in opts:
     st['generation']=dict(configured=True,protocol=opts.get('generation_protocol','openai_chat'),model=opts['generation_model'],model_id='openai-chat:'+opts['generation_model'],endpoint=opts['generation_base_url'],has_credential=True,dimension=None,profile_id=None)
    if 'embedding_model' in opts:
     dim=opts.get('embedding_dimension',4)
     st['embedding']=dict(configured=True,protocol=opts.get('embedding_protocol','openai_chat'),model=opts['embedding_model'],model_id='openai:'+opts['embedding_model'],endpoint=opts['embedding_base_url'],has_credential=True,dimension=dim,profile_id='vec-1')
    ms_file.write_text(json.dumps(st))
  final=status(result,n);save(final);emit(**final)
 elif not file.exists():
  emit(outcome='rejected',error=dict(code='operation_missing'));sys.exit(1)
 else:
  if action=='cancel':cancel.write_text('requested')
  emit(**json.loads(file.read_text()))
"#;

#[test]
#[cfg(target_os = "macos")]
fn session_diagnostics_project_real_helper_failure_without_reading_its_journal() {
    let f = Fixture::new();
    let observations = SessionObservations::default();
    let host = f.host().with_observations(observations.clone());
    let approval = f.approve(&host);
    f.behavior("operation_failure");
    let reply = host.apply(approval, |_| {}).unwrap();
    assert_eq!(reply.outcome, OpsOutcome::Failed);
    let summary = observations.summary().unwrap();
    assert!(summary.coverage.installer_ops);
    assert!(summary.recent.is_empty() && summary.operations.is_empty());
    let snapshot = &summary.installer_ops.recent[0];
    assert_eq!(snapshot.operation_id, reply.operation_id);
    assert_eq!(snapshot.phase, Some(OpsServicePhase::Service));
    assert_eq!(snapshot.outcome, OpsOutcome::Failed);
    assert_eq!(snapshot.error_code, Some(OpsErrorCode::OperationFailed));
    let references = host.references().unwrap();
    assert_eq!(references.operations[0].operation_id, reply.operation_id);
    observations.reset().unwrap();
    assert!(
        observations
            .summary()
            .unwrap()
            .installer_ops
            .recent
            .is_empty()
    );
    let status = host
        .operation_status(OpsStatusInput {
            operation_id: reply.operation_id,
        })
        .unwrap();
    assert_eq!(status.outcome, OpsOutcome::Failed);
    assert_eq!(
        observations.summary().unwrap().installer_ops.recent[0].operation_id,
        status.operation_id
    );
}

#[test]
#[cfg(any(target_os = "macos", target_os = "linux"))]
fn independent_missing_target_inspection_and_unhealthy_result_are_preserved() {
    let f = Fixture::new();
    let host = f.host();
    let reply = host.inspect();
    assert_eq!(reply.outcome, OpsOutcome::Succeeded);
    assert_eq!(
        reply.components.unwrap().resources,
        Some(OpsRuntimeResources::MissingExecutable)
    );
    let reply = host.config_validate();
    assert_eq!(reply.outcome, OpsOutcome::Rejected);
    assert_eq!(reply.error, Some(OpsErrorCode::ConfigurationInvalid));
    assert_eq!(reply.exit_code, Some(1));
}

#[test]
fn absent_target_provisioning_is_unavailable_and_invalid_storage_stays_distinct() {
    let f = Fixture::new();
    fs::remove_file(f.support.join("target.json")).unwrap();
    assert_eq!(
        f.host().inspect().bridge_error,
        Some(OpsBridgeError::Unavailable)
    );
    fs::remove_dir_all(&f.support).unwrap();
    assert_eq!(
        f.host().inspect().bridge_error,
        Some(OpsBridgeError::Unavailable)
    );
    assert!(f.host().references().unwrap().operations.is_empty());
    fs::write(&f.support, b"not a directory").unwrap();
    assert_eq!(
        f.host().inspect().bridge_error,
        Some(OpsBridgeError::Storage)
    );
}

#[test]
fn non_utf8_native_path_returns_unavailable_without_panicking() {
    use std::{ffi::OsString, os::unix::ffi::OsStringExt};
    let mut f = Fixture::new();
    f.home.push(OsString::from_vec(vec![0xff]));
    assert_eq!(
        f.host().inspect().bridge_error,
        Some(OpsBridgeError::Unavailable)
    );
}
#[test]
#[cfg(any(target_os = "macos", target_os = "linux"))]
fn approvals_are_one_shot_expiring_and_bound_to_exact_plan_and_target() {
    let f = Fixture::new();
    let host = f.host();
    let mut a = f.approve(&host);
    let original = a.clone();
    a.plan_id = "c".repeat(64);
    assert_eq!(
        host.apply(a, |_| {}).unwrap_err(),
        OpsBridgeError::StaleApproval
    );
    assert_eq!(
        host.apply(original, |_| {}).unwrap_err(),
        OpsBridgeError::StaleApproval
    );
    let a = f.approve(&host);
    host.0
        .approvals
        .lock()
        .unwrap()
        .get_mut(&a.approval_id)
        .unwrap()
        .created = Instant::now() - APPROVAL_TTL;
    assert_eq!(
        host.apply(a, |_| {}).unwrap_err(),
        OpsBridgeError::StaleApproval
    );
    let a = f.approve(&host);
    let mut target: Value =
        serde_json::from_slice(&fs::read(f.support.join("target.json")).unwrap()).unwrap();
    target["package_version"] = "2.0.0".into();
    fs::write(
        f.support.join("target.json"),
        serde_json::to_vec(&target).unwrap(),
    )
    .unwrap();
    assert_eq!(
        host.apply(a, |_| {}).unwrap_err(),
        OpsBridgeError::StaleApproval
    );
    assert!(host.references().unwrap().operations.is_empty());
}
#[test]
#[cfg(any(target_os = "macos", target_os = "linux"))]
fn progress_arrives_during_apply_and_status_cancel_use_independent_children() {
    let f = Fixture::new();
    f.behavior("await_cancel");
    let host = f.host();
    let approval = f.approve(&host);
    let (send, recv) = mpsc::channel();
    let worker = host.clone();
    let thread = std::thread::spawn(move || {
        worker
            .apply(approval, move |v| {
                send.send(v).unwrap();
            })
            .unwrap()
    });
    let event = recv.recv_timeout(Duration::from_secs(3)).unwrap();
    assert!(event.accepted);
    assert!(!thread.is_finished());
    let status = host
        .operation_status(OpsStatusInput {
            operation_id: event.operation_id.clone(),
        })
        .unwrap();
    assert_eq!(status.outcome, OpsOutcome::Pending);
    host.cancel(OpsCancelInput {
        operation_id: event.operation_id.clone(),
        attempt: event.attempt,
    })
    .unwrap();
    assert_eq!(thread.join().unwrap().outcome, OpsOutcome::Cancelled);
    let reopened = f.host();
    assert_eq!(
        reopened.references().unwrap().operations[0].operation_id,
        event.operation_id
    );
    assert_eq!(
        reopened
            .operation_status(OpsStatusInput {
                operation_id: event.operation_id
            })
            .unwrap()
            .outcome,
        OpsOutcome::Cancelled
    );
}
#[test]
#[cfg(any(target_os = "macos", target_os = "linux"))]
fn lost_response_keeps_reference_and_helper_finishes_without_replay() {
    let f = Fixture::new();
    let host = f.host();
    let approval = f.approve(&host);
    f.behavior("slow");
    let mut short = host;
    Arc::get_mut(&mut short.0).unwrap().deadline = Some(Duration::from_millis(200));
    let reply = short.apply(approval, |_| {}).unwrap();
    assert_eq!(reply.outcome, OpsOutcome::Unknown);
    assert_eq!(reply.bridge_error, Some(OpsBridgeError::Timeout));
    let reopened = f.host();
    assert_eq!(
        reopened.references().unwrap().operations[0].operation_id,
        reply.operation_id
    );
    let status = await_terminal_status(&reopened, &reply.operation_id);
    // A slow interpreter can lose the pipe before progress is delivered. Like
    // real Ops, that is a durable pre-mutation failure, not perpetual pending.
    match status.outcome {
        OpsOutcome::Succeeded => {}
        OpsOutcome::Failed => assert_eq!(
            status.status.unwrap().result.unwrap().error,
            Some(OpsErrorCode::ProgressUnavailable)
        ),
        other => panic!("unexpected terminal outcome: {other:?}"),
    }
    assert_eq!(status.attempt, Some(1));
}

#[test]
fn broken_progress_pipe_records_failure_and_can_be_queried_without_replay() {
    let f = Fixture::new();
    f.behavior("broken_progress");
    let host = f.host();
    let reply = host.apply(f.approve(&host), |_| {}).unwrap();
    assert_eq!(reply.outcome, OpsOutcome::Unknown);
    let reopened = f.host();
    let references = reopened.references().unwrap();
    assert_eq!(references.operations.len(), 1);
    assert_eq!(references.operations[0].operation_id, reply.operation_id);
    let status = await_terminal_status(&reopened, &reply.operation_id);
    assert_eq!(status.outcome, OpsOutcome::Failed);
    assert_eq!(status.attempt, Some(1));
    assert_eq!(
        status.status.unwrap().result.unwrap().error,
        Some(OpsErrorCode::ProgressUnavailable)
    );
}

fn await_terminal_status(host: &OpsHost, operation_id: &str) -> OpsOperationReply {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let status = host
            .operation_status(OpsStatusInput {
                operation_id: operation_id.into(),
            })
            .unwrap();
        if status.outcome != OpsOutcome::Pending
            && status.error != Some(OpsErrorCode::OperationMissing)
        {
            return status;
        }
        assert!(
            Instant::now() < deadline,
            "helper did not settle: {status:?}"
        );
        std::thread::sleep(Duration::from_millis(25));
    }
}
#[test]
#[cfg(any(target_os = "macos", target_os = "linux"))]
fn malformed_reference_store_fails_before_dispatch_and_foreign_binding_cannot_resume() {
    let f = Fixture::new();
    let host = f.host();
    let a = f.approve(&host);
    let path = f.support.join("bridge-operations.json");
    fs::write(&path, b"broken").unwrap();
    private(&path);
    assert!(host.apply(a, |_| {}).is_err());
    fs::remove_file(path).unwrap();
    let a = f.approve(&host);
    let reply = host.apply(a, |_| {}).unwrap();
    let mut target: Value =
        serde_json::from_slice(&fs::read(f.support.join("target.json")).unwrap()).unwrap();
    target["target_id"] = "other".into();
    fs::write(
        f.support.join("target.json"),
        serde_json::to_vec(&target).unwrap(),
    )
    .unwrap();
    assert_eq!(
        host.references().unwrap().operations[0].binding_status,
        OpsReferenceBindingStatus::Different
    );
    assert_eq!(
        host.operation_status(OpsStatusInput {
            operation_id: reply.operation_id
        })
        .unwrap_err(),
        OpsBridgeError::ForeignBinding
    );
}
#[test]
#[cfg(any(target_os = "macos", target_os = "linux"))]
fn bundle_and_packaged_pins_reject_tampering_and_extra_files() {
    let f = Fixture::new();
    fs::write(f.support.join("bundle/entry.py"), b"tampered").unwrap();
    assert_eq!(
        f.host().inspect().bridge_error,
        Some(OpsBridgeError::IntegrityFailure)
    );
    let f = Fixture::new();
    fs::write(f.support.join("bundle/packages-extra.py"), b"extra").unwrap();
    assert_eq!(
        f.host().inspect().bridge_error,
        Some(OpsBridgeError::IntegrityFailure)
    );
    let f = Fixture::new();
    fs::write(f.resources.join("ops-provision.json"), b"{}").unwrap();
    assert_eq!(
        f.host().inspect().bridge_error,
        Some(OpsBridgeError::IntegrityFailure)
    );
}

#[test]
fn packaged_ops_runs_without_a_user_provisioned_bundle_and_rejects_damage() {
    let f = Fixture::new();
    fs::rename(f.support.join("bundle"), f.resources.join("ops")).unwrap();
    let host = f.host();
    assert_eq!(host.inspect().outcome, OpsOutcome::Succeeded);
    assert!(!f.support.join("bundle").exists());
    fs::write(f.resources.join("ops/entry.py"), b"corrupt").unwrap();
    assert_eq!(
        host.inspect().bridge_error,
        Some(OpsBridgeError::IntegrityFailure)
    );
}

#[test]
fn damaged_packaged_ops_never_falls_back_to_a_user_bundle() {
    let f = Fixture::new();
    fs::create_dir(f.resources.join("ops")).unwrap();
    assert!(f.host().inspect().bridge_error.is_some());
    fs::remove_dir(f.resources.join("ops")).unwrap();
    assert_eq!(f.host().inspect().outcome, OpsOutcome::Succeeded);
}

#[test]
fn packaged_ops_repairs_only_its_cache_and_preserves_it_when_app_resources_are_removed() {
    let f = Fixture::new();
    let original = fs::read(f.support.join("bundle/entry.py")).unwrap();
    fs::rename(f.support.join("bundle"), f.resources.join("ops")).unwrap();
    let provision: serde_json::Value =
        serde_json::from_slice(&fs::read(f.resources.join("ops-provision.json")).unwrap()).unwrap();
    let cache = f
        .support
        .join("bundles")
        .join(provision["bundle_manifest_sha256"].as_str().unwrap());
    assert_eq!(f.host().inspect().outcome, OpsOutcome::Succeeded);
    assert_eq!(fs::read(cache.join("entry.py")).unwrap(), original);
    let journal = f.support.join("operator-journal");
    fs::write(&journal, b"preserve").unwrap();
    fs::write(cache.join("entry.py"), b"damaged").unwrap();
    assert_eq!(f.host().inspect().outcome, OpsOutcome::Succeeded);
    assert_eq!(fs::read(cache.join("entry.py")).unwrap(), original);
    let damaged = fs::read_dir(f.support.join("bundles"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| {
            path.file_name()
                .unwrap()
                .to_string_lossy()
                .starts_with("damaged-")
        })
        .unwrap();
    assert_eq!(fs::read(damaged.join("entry.py")).unwrap(), b"damaged");
    fs::remove_dir_all(&f.resources).unwrap();
    assert_eq!(fs::read(cache.join("entry.py")).unwrap(), original);
    assert_eq!(fs::read(journal).unwrap(), b"preserve");
}

#[test]
fn an_intact_ops_installation_is_usable_while_repairs_wait_for_provisioning() {
    let f = Fixture::new();
    fs::rename(f.support.join("bundle"), f.resources.join("ops")).unwrap();
    let host = f.host();
    assert_eq!(host.inspect().outcome, OpsOutcome::Succeeded);
    let lock = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(f.support.join("bundles/provision.lock"))
        .unwrap();
    lock.lock().unwrap();
    assert_eq!(host.inspect().outcome, OpsOutcome::Succeeded);
    let provision: Value =
        serde_json::from_slice(&fs::read(f.resources.join("ops-provision.json")).unwrap()).unwrap();
    let cache = f
        .support
        .join("bundles")
        .join(provision["bundle_manifest_sha256"].as_str().unwrap());
    fs::write(cache.join("entry.py"), b"damaged").unwrap();
    assert_eq!(host.inspect().bridge_error, Some(OpsBridgeError::Busy));
    // A forked child may still hold a duplicate of the open file description.
    lock.unlock().unwrap();
    assert_eq!(host.inspect().outcome, OpsOutcome::Succeeded);
}

fn child(
    script: &str,
    deadline: Duration,
    request: Value,
    emit: impl Fn(OpsProgress) + Send + 'static,
) -> Result<(Value, i32), OpsBridgeError> {
    let dir = fixture_dir();
    let file = dir.path().join("child.py");
    fs::write(&file, script).unwrap();
    let host = OpsHost::new(None, None, None);
    let action = if request["action"] == "apply" {
        OpsAction::Apply
    } else {
        OpsAction::Inspect
    };
    let guard = host.enter(action).unwrap();
    process::run(
        trust::Launch {
            executable: PathBuf::from("/usr/bin/python3"),
            args: vec![
                "-I".into(),
                "-S".into(),
                "-B".into(),
                file.to_str().unwrap().into(),
            ],
            env: Default::default(),
            cwd: dir.path().into(),
        },
        request,
        deadline,
        guard,
        emit,
    )
}
#[test]
#[cfg(any(target_os = "macos", target_os = "linux"))]
fn real_children_bound_streams_deadlines_and_inherited_pipe_descendants() {
    for stream in ["stdout", "stderr"] {
        let script = format!(
            "import sys,time\nsys.{stream}.write('x'*1100000)\nsys.{stream}.flush()\ntime.sleep(1)\n"
        );
        assert_eq!(
            child(
                &script,
                Duration::from_secs(2),
                request(OpsAction::Inspect, json!({})),
                |_| {}
            )
            .unwrap_err(),
            OpsBridgeError::OutputTooLarge
        );
    }
    let started = Instant::now();
    assert_eq!(
        child(
            "import time\ntime.sleep(1)",
            Duration::from_millis(50),
            request(OpsAction::Inspect, json!({})),
            |_| {}
        )
        .unwrap_err(),
        OpsBridgeError::Timeout
    );
    assert!(started.elapsed() < Duration::from_secs(1));
    let started = Instant::now();
    let result=child("import os,time,json,sys\nr=json.loads(sys.stdin.readline())\nif os.fork()==0:\n time.sleep(2);os._exit(0)\nprint(json.dumps(dict(protocol_version=1,request_id=r['request_id'],type='result',outcome='rejected',error=dict(code='configuration_invalid'))),flush=True)\nsys.exit(1)\n",Duration::from_secs(4),request(OpsAction::Inspect,json!({})),|_|{}).unwrap();
    assert_eq!(result.1, 1);
    assert!(started.elapsed() < Duration::from_secs(1));
}
#[test]
fn stream_rejects_wrong_identity_duplicate_keys_unknown_enums_and_sequence() {
    let request = request(OpsAction::Apply, json!({"operation_id":"op"}));
    let id = request["request_id"].as_str().unwrap();
    let accepted = json!({"protocol_version":1,"request_id":id,"type":"accepted","operation_id":"op","attempt":1});
    let progress = json!({"protocol_version":1,"request_id":id,"type":"progress","operation_id":"op","attempt":1,"sequence":1,"phase":"service"});
    let mut s = wire::Stream::new(&request).unwrap();
    assert!(s.line(&serde_json::to_vec(&progress).unwrap()).is_err());
    let mut s = wire::Stream::new(&request).unwrap();
    assert!(
        s.line(&serde_json::to_vec(&accepted).unwrap())
            .unwrap()
            .is_some()
    );
    assert!(
        s.line(&serde_json::to_vec(&progress).unwrap())
            .unwrap()
            .is_some()
    );
    assert!(s.line(&serde_json::to_vec(&progress).unwrap()).is_err());
    for changed in [
        json!({"request_id":"foreign"}),
        json!({"protocol_version":2}),
        json!({"operation_id":"foreign"}),
        json!({"attempt":2}),
    ] {
        let mut v = accepted.clone();
        for (k, x) in changed.as_object().unwrap() {
            v[k] = x.clone();
        }
        assert!(
            wire::Stream::new(&request)
                .unwrap()
                .line(&serde_json::to_vec(&v).unwrap())
                .is_err()
        );
    }
    let duplicate = format!(
        "{{\"protocol_version\":1,\"protocol_version\":1,\"request_id\":\"{id}\",\"type\":\"accepted\",\"operation_id\":\"op\",\"attempt\":1}}"
    );
    assert!(
        wire::Stream::new(&request)
            .unwrap()
            .line(duplicate.as_bytes())
            .is_err()
    );
    let r = request_from_inspect();
    let invalid = json!({"protocol_version":1,"request_id":r["request_id"],"type":"result","outcome":"rejected","error":{"code":"secret_provider_exception"}});
    assert!(
        wire::Stream::new(&r)
            .unwrap()
            .line(&serde_json::to_vec(&invalid).unwrap())
            .is_err()
    );
}
fn request_from_inspect() -> Value {
    request(OpsAction::Inspect, json!({}))
}
#[test]
fn renderer_inputs_cannot_supply_paths_commands_or_plan_bodies() {
    for v in [
        json!({"operation":"stop","options":{},"executable":"/bin/sh"}),
        json!({"operation":"shell","options":{}}),
        json!({"operation":"stop","options":{"url":"https://example.invalid"}}),
    ] {
        assert!(serde_json::from_value::<OpsPreflightInput>(v).is_err());
    }
    assert!(
        serde_json::from_value::<OpsApprovalInput>(
            json!({"approvalId":"abc","planId":"a".repeat(64),"plan":{}})
        )
        .is_err()
    );
    assert!(
        OpsOptions {
            http_port: Some(1234),
            ..Default::default()
        }
        .validate(OpsOperation::Register)
        .is_err()
    );
}
#[test]
fn control_admission_remains_available_when_ordinary_helpers_are_reserved() {
    let h = OpsHost::new(None, None, None);
    let guards = (0..4)
        .map(|_| h.enter(OpsAction::Apply).unwrap())
        .collect::<Vec<_>>();
    assert!(matches!(
        h.enter(OpsAction::Inspect),
        Err(OpsBridgeError::Busy)
    ));
    let status = h.enter(OpsAction::OperationStatus).unwrap();
    let cancel = h.enter(OpsAction::Cancel).unwrap();
    drop((guards, status, cancel));
    h.shutdown();
    assert!(matches!(
        h.enter(OpsAction::Inspect),
        Err(OpsBridgeError::ShuttingDown)
    ));
}

#[test]
#[ignore = "requires a prepared local Python environment with Ops dependencies; read-only real subprocess"]
#[cfg(any(target_os = "macos", target_os = "linux"))]
fn real_current_ops_inspect_and_preflight_with_missing_server_runtime() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .ancestors()
        .nth(2)
        .unwrap();
    let python = PathBuf::from(
        std::env::var_os("POWERCONTEXT_OPS_TEST_PYTHON").expect("set explicit prepared Python"),
    );
    let probe = {
        #[cfg(target_os = "linux")]
        let _spawn = HELPER_ACCESS.read().unwrap();
        std::process::Command::new(&python)
            .args([
                "-c",
                "import sysconfig;print(sysconfig.get_path('purelib'))",
            ])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .unwrap()
    }
    .wait_with_output()
    .unwrap();
    assert!(probe.status.success());
    let site = String::from_utf8(probe.stdout).unwrap().trim().to_owned();
    let dir = fixture_dir();
    let home = dir.path().join("home");
    fs::create_dir(&home).unwrap();
    private(&home);
    let target = dir.path().join("target.json");
    fs::write(&target,serde_json::to_vec(&json!({"format_version":1,"target_id":"disposable-native-bridge-test","python_executable":home.join("missing-python"),"package_version":"1.0.0","env_file":home.join("missing.env"),"configuration_owned":true})).unwrap()).unwrap();
    private(&target);
    let entry = dir.path().join("entry.py");
    fs::write(&entry,format!("import sys,runpy\nsys.path[:0]=[{},{}]\nrunpy.run_module('powercontext.ops',run_name='__main__')\n",serde_json::to_string(&root.join("src").to_str().unwrap()).unwrap(),serde_json::to_string(&site).unwrap())).unwrap();
    for action in [OpsAction::Inspect, OpsAction::Preflight] {
        let h = OpsHost::new(None, None, None);
        let guard = h.enter(action).unwrap();
        let fields = if action == OpsAction::Preflight {
            json!({"operation":"remove_registration","options":{}})
        } else {
            json!({})
        };
        let (v, code) = process::run(
            trust::Launch {
                executable: python.clone(),
                args: vec![
                    "-I".into(),
                    "-S".into(),
                    "-B".into(),
                    entry.to_str().unwrap().into(),
                    "--target-file".into(),
                    target.to_str().unwrap().into(),
                    "--state-dir".into(),
                    dir.path().join("state").to_str().unwrap().into(),
                ],
                env: std::collections::BTreeMap::from([
                    ("HOME".into(), home.to_str().unwrap().into()),
                    ("PATH".into(), "/usr/bin:/bin:/usr/sbin:/sbin".into()),
                ]),
                cwd: dir.path().into(),
            },
            request(action, fields),
            Duration::from_secs(30),
            guard,
            |_| {},
        )
        .unwrap();
        if action == OpsAction::Preflight && v["outcome"] == "rejected" {
            // A headless host can observe launchd ownership as unknown. The real
            // runtime must retain its refusal rather than claim a supported removal.
            assert_eq!(code, 1);
            assert_eq!(v["error"]["code"], "ownership_conflict");
            continue;
        }
        assert_eq!(code, 0, "{v}");
        assert_eq!(v["outcome"], "succeeded");
        if action == OpsAction::Inspect {
            assert_eq!(v["components"]["resources"], "missing_executable");
        } else {
            assert_eq!(v["plan"]["operation"], "remove_registration");
            assert_eq!(v["plan"]["effects"]["may_start"], false);
        }
    }
    assert!(!dir.path().join("state").exists());
    assert!(!home.join("missing-python").exists());
}

#[test]
fn fresh_resume_approval_retains_operation_identity_and_advances_attempt() {
    let f = Fixture::new();
    f.behavior("await_cancel");
    let h = f.host();
    let a = f.approve(&h);
    let (send, recv) = mpsc::channel();
    let worker = h.clone();
    let thread = std::thread::spawn(move || {
        worker
            .apply(a, move |e| {
                let _ = send.send(e);
            })
            .unwrap()
    });
    let e = recv.recv_timeout(Duration::from_secs(3)).unwrap();
    h.cancel(OpsCancelInput {
        operation_id: e.operation_id.clone(),
        attempt: 1,
    })
    .unwrap();
    assert_eq!(thread.join().unwrap().outcome, OpsOutcome::Cancelled);
    fs::remove_file(f.support.join(format!("{}.test-cancel", e.operation_id))).unwrap();
    f.behavior("");
    let approval = h
        .preflight(OpsPreflightInput {
            operation: OpsOperation::RemoveRegistration,
            options: OpsOptions::default(),
            resume: Some(OpsResumeReference {
                operation_id: e.operation_id.clone(),
                expected_attempt: 1,
            }),
            setup: None,
            previous_operation_id: None,
        })
        .unwrap()
        .approval
        .unwrap();
    let result = h
        .resume(
            OpsApprovalInput {
                approval_id: approval.approval_id,
                plan_id: approval.plan_id,
            },
            |_| {},
        )
        .unwrap();
    assert_eq!(result.operation_id, e.operation_id);
    assert_eq!(result.attempt, Some(2));
    assert_eq!(result.outcome, OpsOutcome::Succeeded);
    assert_eq!(h.references().unwrap().operations.len(), 1);
}

#[test]
fn quit_closes_admission_and_preserves_accepted_helper_outcome() {
    let f = Fixture::new();
    f.behavior("await_release");
    let h = f.host();
    let a = f.approve(&h);
    let (send, recv) = mpsc::channel();
    let worker = h.clone();
    let thread = std::thread::spawn(move || {
        worker
            .apply(a, move |e| {
                let _ = send.send(e);
            })
            .unwrap()
    });
    let event = recv.recv_timeout(Duration::from_secs(3)).unwrap();
    h.shutdown();
    let result = thread.join().unwrap();
    assert_eq!(result.outcome, OpsOutcome::Unknown);
    assert_eq!(result.bridge_error, Some(OpsBridgeError::ShuttingDown));
    assert_eq!(h.inspect().bridge_error, Some(OpsBridgeError::ShuttingDown));
    fs::write(
        f.support
            .join(format!("{}.test-release", event.operation_id)),
        b"continue",
    )
    .unwrap();
    let status = await_terminal_status(&f.host(), &event.operation_id);
    assert_eq!(status.outcome, OpsOutcome::Succeeded);
}

#[test]
fn original_builder_runtime_file_aliases_are_supported_but_external_links_are_rejected() {
    use std::os::unix::fs::symlink;
    let f = Fixture::new();
    let root = f.support.join("bundle");
    symlink("helper", root.join("runtime/alias")).unwrap();
    let mut manifest: Value =
        serde_json::from_slice(&fs::read(root.join("bundle.json")).unwrap()).unwrap();
    manifest["python_relative"] = "runtime/alias".into();
    manifest["files_sha256"]["runtime/alias"] = manifest["files_sha256"]["runtime/helper"].clone();
    manifest["installed_bytes"] = (manifest["installed_bytes"].as_u64().unwrap()
        + fs::metadata(root.join("runtime/helper")).unwrap().len())
    .into();
    let bytes = serde_json::to_vec(&manifest).unwrap();
    fs::write(root.join("bundle.json"), &bytes).unwrap();
    fs::write(f.resources.join("ops-provision.json"),serde_json::to_vec(&json!({"format_version":1,"binding_mode":"target_file","bundle_manifest_sha256":trust::sha256(&bytes)})).unwrap()).unwrap();
    assert_eq!(f.host().inspect().outcome, OpsOutcome::Succeeded);
    fs::copy(root.join("runtime/helper"), f.support.join("outside")).unwrap();
    fs::remove_file(root.join("runtime/alias")).unwrap();
    symlink("../../outside", root.join("runtime/alias")).unwrap();
    assert_eq!(
        f.host().inspect().bridge_error,
        Some(OpsBridgeError::IntegrityFailure)
    );
}

#[test]
fn managed_catalog_copy_is_private_immutable_and_pinned_across_launches() {
    let f = Fixture::new();
    fs::create_dir(f.resources.join("server")).unwrap();
    let bytes = b"{\"synthetic_catalog\":1}";
    let digest = trust::sha256(bytes);
    fs::write(f.resources.join("server/catalog.json"), bytes).unwrap();
    let mut provision: Value =
        serde_json::from_slice(&fs::read(f.resources.join("ops-provision.json")).unwrap()).unwrap();
    provision["binding_mode"] = "managed_catalog".into();
    provision["catalog_sha256"] = digest.clone().into();
    fs::write(
        f.resources.join("ops-provision.json"),
        serde_json::to_vec(&provision).unwrap(),
    )
    .unwrap();
    let h = f.host();
    let binding = h.0.trust.binding().unwrap();
    let launch = h.0.trust.launch(&binding).unwrap();
    let copy = PathBuf::from(&launch.args[5]);
    assert_eq!(copy, f.support.join(format!("catalog-{digest}.json")));
    assert_eq!(fs::read(&copy).unwrap(), bytes);
    fs::write(&copy, b"changed").unwrap();
    assert!(matches!(
        h.0.trust.launch(&binding),
        Err(OpsBridgeError::IntegrityFailure)
    ));
    fs::write(f.resources.join("server/catalog.json"), b"changed").unwrap();
    assert!(matches!(
        h.0.trust.binding(),
        Err(OpsBridgeError::IntegrityFailure)
    ));
}

#[cfg(target_os = "linux")]
#[test]
fn linux_runtime_environment_is_preserved_only_for_a_private_owned_directory() {
    use std::os::unix::fs::PermissionsExt;

    let dir = fixture_dir();
    private(dir.path());
    assert_eq!(
        trust::trusted_linux_runtime_dir_from(Some(dir.path().to_path_buf())).as_deref(),
        dir.path().to_str()
    );
    assert_eq!(
        trust::trusted_linux_runtime_dir_from(Some(PathBuf::new())),
        trust::trusted_linux_runtime_dir_from(None)
    );

    fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o755)).unwrap();
    assert!(trust::trusted_linux_runtime_dir_from(Some(dir.path().to_path_buf())).is_none());
}

#[cfg(target_os = "linux")]
#[test]
fn linux_xdg_home_environment_preserves_a_non_default_layout() {
    let dir = fixture_dir();
    let values = [
        ("XDG_CONFIG_HOME", dir.path().join("config")),
        ("XDG_DATA_HOME", dir.path().join("data")),
        ("XDG_STATE_HOME", dir.path().join("state")),
        ("XDG_CACHE_HOME", dir.path().join("cache")),
    ]
    .into_iter()
    .collect::<std::collections::BTreeMap<_, _>>();
    let environment =
        trust::trusted_linux_xdg_environment_from(|name| values.get(name).cloned()).unwrap();
    for (name, path) in values {
        assert_eq!(environment.get(name).map(String::as_str), path.to_str());
    }

    let relative = std::collections::BTreeMap::from([
        ("XDG_CONFIG_HOME", PathBuf::from("relative/config")),
        ("XDG_DATA_HOME", dir.path().join("data")),
    ]);
    let environment =
        trust::trusted_linux_xdg_environment_from(|name| relative.get(name).cloned()).unwrap();
    assert!(!environment.contains_key("XDG_CONFIG_HOME"));
    assert_eq!(
        environment.get("XDG_DATA_HOME").map(String::as_str),
        relative.get("XDG_DATA_HOME").and_then(|path| path.to_str())
    );

    let parent = std::collections::BTreeMap::from([
        ("XDG_CONFIG_HOME", dir.path().join("config/../config")),
        ("XDG_DATA_HOME", dir.path().join("data")),
    ]);
    let environment =
        trust::trusted_linux_xdg_environment_from(|name| parent.get(name).cloned()).unwrap();
    assert!(!environment.contains_key("XDG_CONFIG_HOME"));
    assert_eq!(
        environment.get("XDG_DATA_HOME").map(String::as_str),
        parent.get("XDG_DATA_HOME").and_then(|path| path.to_str())
    );

    let empty = [
        ("XDG_CONFIG_HOME", PathBuf::new()),
        ("XDG_DATA_HOME", PathBuf::new()),
        ("XDG_STATE_HOME", PathBuf::new()),
        ("XDG_CACHE_HOME", PathBuf::new()),
    ]
    .into_iter()
    .collect::<std::collections::BTreeMap<_, _>>();
    assert!(
        trust::trusted_linux_xdg_environment_from(|name| empty.get(name).cloned())
            .unwrap()
            .is_empty()
    );
}

#[cfg(target_os = "linux")]
#[test]
fn linux_desktop_support_dir_uses_the_validated_xdg_data_base() {
    let dir = fixture_dir();
    let home = dir.path().join("home");
    fs::create_dir_all(&home).unwrap();

    for configured in [
        Some(dir.path().join("pc-xdg/child/../data")),
        Some(PathBuf::from("relative-data")),
        Some(PathBuf::new()),
        None,
    ] {
        let data_home = super::resolve_local_data_dir_from(
            Some(dir.path().join("tauri-local-data")),
            Some(&home),
            configured,
        )
        .unwrap();
        let host = OpsHost::new(None, Some(data_home), Some(home.clone()));
        let expected = home.join(".local/share/PowerContext/Ops");
        assert_eq!(host.0.trust.support.as_deref(), Some(expected.as_path()));
    }

    let override_dir = dir.path().join("custom-data");
    let data_home =
        trust::trusted_linux_data_home_from(Some(&home), Some(override_dir.clone())).unwrap();
    let host = OpsHost::new(None, Some(data_home), Some(home));
    let expected = override_dir.join("PowerContext/Ops");
    assert_eq!(host.0.trust.support.as_deref(), Some(expected.as_path()));
}

#[test]
fn database_admission_v1_extensions_remain_bounded_and_actionable() {
    let r = request(OpsAction::Inspect, json!({}));
    let v = json!({"protocol_version":1,"request_id":r["request_id"],"type":"result","outcome":"succeeded","components":{"support":"supported","registration":"not_installed","definition":"unknown","manager_ownership":"not_loaded","manager":"inactive","liveness":"unknown","readiness":"not_probed","endpoint":null,"maintenance":null,"resources":"missing_executable","configuration":"missing_or_invalid","database":{"classification":"existing_ready","allowed_to_start":true,"fingerprint":"a".repeat(64),"reason":"server_ready"}}});
    let mut stream = wire::Stream::new(&r).unwrap();
    stream.line(&serde_json::to_vec(&v).unwrap()).unwrap();
    assert_eq!(
        wire::inspection(&stream.finish().unwrap(), 0)
            .unwrap()
            .components
            .unwrap()
            .database,
        Some(OpsDatabaseClassification::ExistingReady)
    );
    for code in [
        "database_recovery_required",
        "database_migration_required",
        "database_configuration_mismatch",
        "database_snapshot_too_large",
        "database_snapshot_space_insufficient",
        "database_admission_timeout",
        "database_changed_during_admission",
    ] {
        let r = request(
            OpsAction::Preflight,
            json!({"operation":"start","options":{}}),
        );
        let v = json!({"protocol_version":1,"request_id":r["request_id"],"type":"result","outcome":"rejected","error":{"code":code}});
        let mut stream = wire::Stream::new(&r).unwrap();
        stream.line(&serde_json::to_vec(&v).unwrap()).unwrap();
        assert_eq!(
            serde_json::to_value(wire::error(&stream.finish().unwrap()["error"]).unwrap()).unwrap(),
            code
        );
    }
}

#[test]
#[ignore = "requires an independently produced native Ops bundle and externally supplied manifest pin"]
fn actual_independent_bundle_runs_through_native_trust_and_read_only_bridge() {
    fn copy(source: &Path, destination: &Path) {
        fs::create_dir_all(destination).unwrap();
        for item in fs::read_dir(source).unwrap() {
            let item = item.unwrap();
            let path = item.path();
            let to = destination.join(item.file_name());
            let metadata = fs::symlink_metadata(&path).unwrap();
            if metadata.file_type().is_symlink() {
                std::os::unix::fs::symlink(fs::read_link(path).unwrap(), to).unwrap();
            } else if metadata.is_dir() {
                copy(&path, &to);
            } else {
                assert!(metadata.is_file());
                fs::copy(path, to).unwrap();
            }
        }
    }
    let source = PathBuf::from(
        std::env::var_os("POWERCONTEXT_OPS_TEST_BUNDLE").expect("set produced bundle directory"),
    );
    let pin = std::env::var("POWERCONTEXT_OPS_TEST_BUNDLE_SHA256")
        .expect("set externally approved manifest pin");
    assert!(trust::is_digest(&pin));
    let f = Fixture::new();
    fs::remove_dir_all(f.support.join("bundle")).unwrap();
    let bundle = f.resources.join("ops");
    copy(&source, &bundle);
    fs::write(
        f.resources.join("ops-provision.json"),
        serde_json::to_vec(
            &json!({"format_version":1,"binding_mode":"target_file","bundle_manifest_sha256":pin}),
        )
        .unwrap(),
    )
    .unwrap();
    let host = f.host();
    // The same artifact must accept host-only v2 requests and bound v1
    // Server requests. Exercise the packaged entry before Server provisioning.
    assert_host_discovery(&host, host.0.trust.host_launch().unwrap());
    let inspection = host.inspect();
    assert_eq!(inspection.outcome, OpsOutcome::Succeeded, "{inspection:?}");
    assert_eq!(
        inspection.components.unwrap().resources,
        Some(OpsRuntimeResources::MissingExecutable)
    );
    let preflight = host
        .preflight(OpsPreflightInput {
            operation: OpsOperation::RemoveRegistration,
            options: OpsOptions::default(),
            resume: None,
            setup: None,
            previous_operation_id: None,
        })
        .unwrap();
    assert!(preflight.bridge_error.is_none(), "{preflight:?}");
    if preflight.outcome == OpsOutcome::Succeeded {
        assert!(!preflight.approval.unwrap().effects.may_start);
    } else {
        assert_eq!(preflight.outcome, OpsOutcome::Rejected);
        assert_eq!(preflight.error, Some(OpsErrorCode::OwnershipConflict));
    }
    assert!(host.references().unwrap().operations.is_empty());
    assert!(!f.support.join("state").exists());
    let dependency = bundle.join("packages/powercontext/ops/__init__.py");
    let mut bytes = fs::read(&dependency).unwrap();
    bytes.extend_from_slice(b"\n# changed disposable dependency\n");
    fs::write(dependency, bytes).unwrap();
    assert_eq!(
        host.inspect().bridge_error,
        Some(OpsBridgeError::IntegrityFailure)
    );
}

#[test]
fn reopening_preserves_approved_action_and_rejects_different_recovery_options() {
    let f = Fixture::new();
    let host = f.host();
    let approval = f.approve(&host);
    let approval_id = approval.approval_id.clone();
    let (send, receive) = mpsc::channel();
    let result = host
        .apply(approval, move |event| {
            let _ = send.send(event);
        })
        .unwrap();
    let progress = receive.recv_timeout(Duration::from_secs(3)).unwrap();
    assert_eq!(progress.approval_id.as_deref(), Some(approval_id.as_str()));
    let reopened = f.host();
    let references = reopened.references().unwrap();
    let reference = &references.operations[0];
    assert_eq!(reference.operation_id, result.operation_id);
    assert_eq!(reference.operation, Some(OpsOperation::RemoveRegistration));
    assert_eq!(reference.options.as_ref().unwrap().wire_value(), json!({}));
    assert!(matches!(
        reopened.preflight(OpsPreflightInput {
            operation: OpsOperation::Register,
            options: OpsOptions {
                start_on_login: Some(false),
                ..Default::default()
            },
            resume: Some(OpsResumeReference {
                operation_id: result.operation_id,
                expected_attempt: 1
            }),
            setup: None,
            previous_operation_id: None,
        }),
        Err(OpsBridgeError::InvalidInput)
    ));
}

#[test]
fn legacy_operation_references_remain_queryable_without_inventing_an_action() {
    let f = Fixture::new();
    let host = f.host();
    let result = host.apply(f.approve(&host), |_| {}).unwrap();
    let path = f.support.join("bridge-operations.json");
    let mut document: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    for field in ["operation", "options"] {
        document["operations"][0]
            .as_object_mut()
            .unwrap()
            .remove(field);
    }
    fs::write(&path, serde_json::to_vec(&document).unwrap()).unwrap();
    let reopened = f.host();
    assert!(
        reopened.references().unwrap().operations[0]
            .operation
            .is_none()
    );
    assert_eq!(
        reopened
            .operation_status(OpsStatusInput {
                operation_id: result.operation_id
            })
            .unwrap()
            .outcome,
        OpsOutcome::Succeeded
    );
}

#[test]
fn local_handoff_requires_independent_positive_ownership_and_service_facts() {
    let mut components: OpsComponents = serde_json::from_value(json!({
        "managerOwnership":"owned", "manager":"active", "registration":"installed", "definition":"current",
        "configuration":"valid", "liveness":"live", "resources":"present", "installationId":"personal-a",
        "endpoint":"http://127.0.0.1:8123"
    })).unwrap();
    assert_eq!(
        OpsHost::owned_endpoint(&components).unwrap(),
        "http://127.0.0.1:8123"
    );
    components.manager_ownership = Some(OpsManagerOwnership::Foreign);
    assert!(OpsHost::owned_endpoint(&components).is_err());
    components.manager_ownership = Some(OpsManagerOwnership::Owned);
    components.resources = Some(OpsRuntimeResources::MissingExecutable);
    assert!(OpsHost::owned_endpoint(&components).is_err());
    components.resources = Some(OpsRuntimeResources::Present);
    components.installation_id = None;
    assert!(OpsHost::owned_endpoint(&components).is_err());
}

#[test]
fn local_handoff_is_bound_to_the_pinned_catalog_and_observed_resource_digest() {
    let f = Fixture::new();
    // This valid catalog omits ResourceFile.executable=false. Python's ResourceCatalog accepts it.
    let catalog = include_bytes!("../../tests/fixtures/local-setup-catalog.json").to_vec();
    let digest = "1a41e4f4b604815d6b6ed2a76679786a1f5795aed2549542aeeb643094f12c7e";
    fs::create_dir_all(f.resources.join("server")).unwrap();
    fs::write(f.resources.join("server/catalog.json"), &catalog).unwrap();
    let provision = f.resources.join("ops-provision.json");
    let mut value: Value = serde_json::from_slice(&fs::read(&provision).unwrap()).unwrap();
    value["binding_mode"] = "managed_catalog".into();
    value["catalog_sha256"] = trust::sha256(&catalog).into();
    fs::write(provision, serde_json::to_vec(&value).unwrap()).unwrap();
    let mut components: OpsComponents =
        serde_json::from_value(json!({"resourceId":"resource-a", "resourceDigest":digest}))
            .unwrap();
    let host = f.host();
    assert_eq!(
        host.0.trust.connection_server_version(&components).unwrap(),
        "1.4.2"
    );
    f.behavior("owned");
    assert_eq!(
        host.connection_target().unwrap(),
        ("http://127.0.0.1:8000".into(), "1.4.2".into())
    );
    f.behavior("replaced");
    assert!(matches!(
        host.connection_target(),
        Err(OpsBridgeError::Unavailable)
    ));
    components.resource_digest = Some("a".repeat(64));
    assert!(matches!(
        host.0.trust.connection_server_version(&components),
        Err(OpsBridgeError::IntegrityFailure)
    ));
}

#[derive(Default)]
struct TestVault(std::sync::Mutex<std::collections::HashMap<String, String>>);

impl crate::credentials::Vault for TestVault {
    fn put(
        &self,
        id: &crate::credentials::CredentialId,
        secret: &crate::credentials::Secret,
    ) -> Result<(), crate::error::SafeError> {
        self.0
            .lock()
            .unwrap()
            .insert(id.as_str().to_string(), secret.expose().to_string());
        Ok(())
    }

    fn read(
        &self,
        id: &crate::credentials::CredentialId,
    ) -> Result<crate::credentials::Secret, crate::error::SafeError> {
        let value = self
            .0
            .lock()
            .unwrap()
            .get(id.as_str())
            .cloned()
            .ok_or(crate::error::SafeError::CredentialMissing)?;
        crate::credentials::Secret::new(value)
    }

    fn delete(&self, id: &crate::credentials::CredentialId) -> Result<(), crate::error::SafeError> {
        self.0.lock().unwrap().remove(id.as_str());
        Ok(())
    }
}

#[test]
fn local_model_status_check_save_and_reopen_persist_vault_and_readback() {
    let f = Fixture::new();
    let host = f.host();
    let vault = Arc::new(TestVault::default());
    let store_path = f.support.join("local-models.json");
    let store =
        crate::local_models::LocalModelStore::open(store_path.clone(), vault.clone()).unwrap();

    let check = host.check_local_model(
        Some(&store),
        OpsLocalModelCheckInput {
            capability: LocalModelCapability::Generation,
            protocol: ModelProtocol::OpenaiChat,
            endpoint: "https://api.example.com/v1/".into(),
            model: Some("qwen-plus".into()),
            dimension: None,
            api_key: Some(crate::credentials::Secret::new("sk-first".into()).unwrap()),
            use_stored_credential: false,
        },
    );
    assert_eq!(check.outcome, OpsOutcome::Succeeded);
    assert!(check.model_validated);
    assert!(check.available_models.contains(&"qwen-plus".to_string()));

    let saved = host.save_local_model_config(
        &store,
        OpsLocalModelSaveInput {
            capability: LocalModelCapability::Generation,
            protocol: ModelProtocol::OpenaiChat,
            endpoint: "https://api.example.com/v1".into(),
            model: "qwen-plus".into(),
            dimension: None,
            api_key: Some(crate::credentials::Secret::new("sk-first".into()).unwrap()),
            use_stored_credential: false,
            storage: crate::credentials::StorageChoice::Persistent,
            restart: true,
        },
        |_| {},
    );
    assert_eq!(saved.outcome, OpsOutcome::Succeeded);
    let saved_json = fs::read_to_string(&store_path).unwrap();
    assert!(!saved_json.contains("sk-first"));

    // Simulate app restart: reload store from disk with same Vault.
    let reopened_store = crate::local_models::LocalModelStore::open(store_path, vault).unwrap();
    let reopened_status = host.model_status(Some(&reopened_store));
    let generation = reopened_status.generation.unwrap();
    assert!(generation.configured);
    assert_eq!(generation.model.as_deref(), Some("qwen-plus"));
    assert_eq!(
        generation.credential_state,
        crate::local_models::LocalModelCredentialState::VaultStored
    );

    // Reusing stored credential works on same endpoint, but fails when switching endpoint.
    let same_endpoint = host.check_local_model(
        Some(&reopened_store),
        OpsLocalModelCheckInput {
            capability: LocalModelCapability::Generation,
            protocol: ModelProtocol::OpenaiChat,
            endpoint: "https://api.example.com/v1".into(),
            model: Some("qwen-max".into()),
            dimension: None,
            api_key: None,
            use_stored_credential: true,
        },
    );
    assert_eq!(same_endpoint.outcome, OpsOutcome::Succeeded);

    let changed_endpoint = host.check_local_model(
        Some(&reopened_store),
        OpsLocalModelCheckInput {
            capability: LocalModelCapability::Generation,
            protocol: ModelProtocol::OpenaiChat,
            endpoint: "https://other.example.com/v1".into(),
            model: Some("qwen-max".into()),
            dimension: None,
            api_key: None,
            use_stored_credential: true,
        },
    );
    assert_eq!(changed_endpoint.outcome, OpsOutcome::Rejected);
    assert_eq!(
        changed_endpoint.error,
        Some(OpsErrorCode::CredentialMissing)
    );
}

#[test]
fn failed_model_save_and_activation_rollback_preserve_previous_vault_entry() {
    let f = Fixture::new();
    let host = f.host();
    let vault = Arc::new(TestVault::default());
    let store = crate::local_models::LocalModelStore::open(
        f.support.join("local-models.json"),
        vault.clone(),
    )
    .unwrap();

    let first = host.save_local_model_config(
        &store,
        OpsLocalModelSaveInput {
            capability: LocalModelCapability::Generation,
            protocol: ModelProtocol::OpenaiChat,
            endpoint: "https://provider-a.example/v1".into(),
            model: "qwen-plus".into(),
            dimension: None,
            api_key: Some(crate::credentials::Secret::new("sk-working".into()).unwrap()),
            use_stored_credential: false,
            storage: crate::credentials::StorageChoice::Persistent,
            restart: true,
        },
        |_| {},
    );
    assert_eq!(first.outcome, OpsOutcome::Succeeded);

    f.behavior("activation_failed_restored");
    let failed = host.save_local_model_config(
        &store,
        OpsLocalModelSaveInput {
            capability: LocalModelCapability::Generation,
            protocol: ModelProtocol::OpenaiChat,
            endpoint: "https://provider-b.example/v1".into(),
            model: "qwen-max".into(),
            dimension: None,
            api_key: Some(crate::credentials::Secret::new("sk-broken".into()).unwrap()),
            use_stored_credential: false,
            storage: crate::credentials::StorageChoice::Persistent,
            restart: true,
        },
        |_| {},
    );
    assert_eq!(failed.outcome, OpsOutcome::Failed);
    assert_eq!(failed.error, Some(OpsErrorCode::ActivationFailedRestored));

    let restored_secret = store
        .resolve_for_check(
            LocalModelCapability::Generation,
            "https://provider-a.example/v1",
            None,
            true,
        )
        .unwrap();
    let crate::local_models::PreparedModelCredential::Secret(secret) = restored_secret else {
        panic!("expected restored secret in vault");
    };
    assert_eq!(secret.expose(), "sk-working");
    let status = host.model_status(Some(&store));
    assert_eq!(
        status.generation.unwrap().model.as_deref(),
        Some("qwen-plus")
    );
}

#[test]
fn agent_model_check_handles_unchanged_staged_rejected_and_applied() {
    let f = Fixture::new();
    let host = f.host();
    let vault = Arc::new(TestVault::default());
    let store =
        crate::local_models::LocalModelStore::open(f.support.join("local-models.json"), vault)
            .unwrap();

    let initial = host.model_status(Some(&store));
    let unchanged = host.check_agent_model_config(
        &store,
        OpsAgentModelCheckInput {
            capability: LocalModelCapability::Generation,
            baseline_revision: initial.revision.clone(),
        },
        |_| {},
    );
    assert_eq!(unchanged.status, OpsAgentModelCheckStatus::Unchanged);

    // Rejected when Agent exposes secret in staging file.
    let staging_path = f.support.join("agent-model-staging.json");
    fs::write(
        &staging_path,
        r#"{"generation":{"protocol":"openai_chat","endpoint":"https://api.example/v1","model":"qwen-plus","api_key":"sk-leaked"}}"#,
    )
    .unwrap();
    let rejected = host.check_agent_model_config(
        &store,
        OpsAgentModelCheckInput {
            capability: LocalModelCapability::Generation,
            baseline_revision: initial.revision.clone(),
        },
        |_| {},
    );
    assert_eq!(rejected.status, OpsAgentModelCheckStatus::Rejected);
    assert_eq!(
        rejected.error,
        Some(OpsErrorCode::CredentialExposedInStaging)
    );

    // Clean staged entry without credential prompts Desktop user for credential.
    fs::write(
        &staging_path,
        r#"{"generation":{"protocol":"openai_chat","endpoint":"https://api.example/v1","model":"qwen-plus"}}"#,
    )
    .unwrap();
    let staged = host.check_agent_model_config(
        &store,
        OpsAgentModelCheckInput {
            capability: LocalModelCapability::Generation,
            baseline_revision: initial.revision.clone(),
        },
        |_| {},
    );
    assert_eq!(
        staged.status,
        OpsAgentModelCheckStatus::StagedNeedsCredential
    );
    assert_eq!(staged.staged.unwrap().model, "qwen-plus");

    // Applied when Agent configured model directly via Ops and revision advanced.
    fs::remove_file(&staging_path).unwrap();
    fs::write(
        f.support.join("models_state.json"),
        r#"{"generation":{"configured":true,"protocol":"openai_chat","model":"qwen-plus","model_id":"openai-chat:qwen-plus","endpoint":"https://api.example/v1","has_credential":true,"dimension":null,"profile_id":null}}"#,
    )
    .unwrap();
    let applied = host.check_agent_model_config(
        &store,
        OpsAgentModelCheckInput {
            capability: LocalModelCapability::Generation,
            baseline_revision: initial.revision,
        },
        |_| {},
    );
    assert_eq!(applied.status, OpsAgentModelCheckStatus::Applied);
    assert_eq!(
        applied
            .model_status
            .unwrap()
            .generation
            .unwrap()
            .model
            .as_deref(),
        Some("qwen-plus")
    );

    // Changing only embedding must keep generation check Unchanged.
    let after_gen = host.model_status(Some(&store));
    let gen_rev = after_gen
        .generation
        .as_ref()
        .and_then(|c| c.revision.clone());
    fs::write(
        f.support.join("models_state.json"),
        r#"{"generation":{"configured":true,"protocol":"openai_chat","model":"qwen-plus","model_id":"openai-chat:qwen-plus","endpoint":"https://api.example/v1","has_credential":true,"dimension":null,"profile_id":null},"embedding":{"configured":true,"protocol":"openai_chat","model":"text-embedding-3-small","model_id":"openai:text-embedding-3-small","endpoint":"https://api.example/v1","has_credential":true,"dimension":4,"profile_id":"vec-1"}}"#,
    )
    .unwrap();
    let gen_unchanged = host.check_agent_model_config(
        &store,
        OpsAgentModelCheckInput {
            capability: LocalModelCapability::Generation,
            baseline_revision: gen_rev,
        },
        |_| {},
    );
    assert_eq!(gen_unchanged.status, OpsAgentModelCheckStatus::Unchanged);

    // Matching staged entry with unchanged revision returns Unchanged instead of restarting.
    fs::write(
        &staging_path,
        r#"{"generation":{"protocol":"openai_chat","endpoint":"https://api.example/v1","model":"qwen-plus"}}"#,
    )
    .unwrap();
    let staged_matching = host.check_agent_model_config(
        &store,
        OpsAgentModelCheckInput {
            capability: LocalModelCapability::Generation,
            baseline_revision: gen_unchanged
                .model_status
                .as_ref()
                .and_then(|s| s.generation.as_ref())
                .and_then(|c| c.revision.clone()),
        },
        |_| {},
    );
    assert_eq!(staged_matching.status, OpsAgentModelCheckStatus::Unchanged);
}

fn discovery_fixture(endpoint: &str) -> Value {
    json!({
        "protocol_version":2,"request_id":"req","type":"result","outcome":"succeeded","schema_version":1,
        "hosts":[{
            "host_id":"codex","instance_ref":"b".repeat(64),"display_name":"Codex",
            "declared_availability":"master_only","install_state":"installed",
            "integration_status":"configured","plugin_enabled":true,"configured_endpoint":endpoint,
            "allow_insecure_http":false,"credential_status":"configured","binding_scope_kind":"workspace_dynamic",
            "configured_scope_id":null,"capture_prompts":true,"host_version":"0.174.0","plugin_version":"1.6.1",
            "bundled_plugin_version":"1.6.2","update_available":true,"host_guidance_code":null,
            "diagnostic_code":null,"supported_actions":["verify"]
        }],
        "other_configurations":[{"host_id":"minimax","source":"known_override","location_hint":null}]
    })
}

#[test]
fn discovery_requires_capture_prompts_and_preserves_unknown_in_ipc() {
    let mut frame = discovery_fixture("https://service.example");
    for capture in [json!(true), json!(false), Value::Null] {
        frame["hosts"][0]["capture_prompts"] = capture.clone();
        let reply = wire::agent_discovery(&frame, 0).unwrap();
        assert_eq!(
            json!(reply)["hosts"][0].get("capturePrompts"),
            Some(&capture)
        );
    }
    frame["hosts"][0]
        .as_object_mut()
        .unwrap()
        .remove("capture_prompts");
    assert!(wire::agent_discovery(&frame, 0).is_err());
}

#[test]
fn discovery_rejects_untrusted_or_incomplete_frames() {
    let valid = discovery_fixture("https://service.example/Team");
    let request = json!({"action":"agent_discover","protocol_version":2,"request_id":"req"});
    for line in [
        valid
            .to_string()
            .replace("\"host_id\":", "\"host_id\":\"codex\",\"host_id\":"),
        valid
            .to_string()
            .replace("\"protocol_version\":2", "\"protocol_version\":1"),
        valid.to_string().replace("\"req\"", "\"other\""),
    ] {
        assert!(
            wire::Stream::new(&request)
                .unwrap()
                .line(line.as_bytes())
                .is_err()
        );
    }
    assert!(wire::agent_discovery(&valid, 1).is_err());
    for (key, value) in [
        ("host_id", json!("other")),
        ("supported_actions", json!(["apply"])),
        ("instance_ref", Value::Null),
        ("instance_ref", json!("B".repeat(64))),
        ("extra", json!(false)),
        ("host_version", json!("/private/path")),
        ("plugin_enabled", json!("false")),
        ("capture_prompts", json!("false")),
        ("diagnostic_code", json!("unexpected")),
    ] {
        let mut frame = valid.clone();
        frame["hosts"][0][key] = value;
        assert!(wire::agent_discovery(&frame, 0).is_err(), "{key}");
    }
    for endpoint in [
        "https://user@host",
        "https://host?x",
        "https://host#x",
        "http://remote",
        "ftp://host",
        "https://host/\n",
        "https://host/../team",
    ] {
        assert!(wire::agent_discovery(&discovery_fixture(endpoint), 0).is_err());
    }
    let mut frame = valid.clone();
    frame["hosts"][0]
        .as_object_mut()
        .unwrap()
        .remove("host_version");
    assert!(wire::agent_discovery(&frame, 0).is_err());
    let mut frame = valid.clone();
    frame["hosts"] = json!([valid["hosts"][0], valid["hosts"][0]]);
    assert!(wire::agent_discovery(&frame, 0).is_err());
    let mut frame = valid.clone();
    frame["other_configurations"][0]["instance_ref"] = json!("b".repeat(64));
    assert!(wire::agent_discovery(&frame, 0).is_err());
    let mut http = discovery_fixture("http://remote/Team");
    http["hosts"][0]["allow_insecure_http"] = json!(true);
    assert!(wire::agent_discovery(&http, 0).is_ok());
}

#[test]
fn discovery_preserves_actionable_diagnostics_without_exposing_a_target() {
    for code in [
        "insecure_endpoint",
        "multiple_plugin_versions",
        "plugin_state_unknown",
        "unsupported_record_version",
        "unsupported_transport",
    ] {
        let mut frame = discovery_fixture("https://service.example");
        let host = &mut frame["hosts"][0];
        host["configured_endpoint"] = Value::Null;
        host["instance_ref"] = Value::Null;
        host["plugin_enabled"] = Value::Null;
        host["integration_status"] = json!("needs_repair");
        host["diagnostic_code"] = json!(code);
        host["supported_actions"] = json!([]);
        let reply = wire::agent_discovery(&frame, 0).unwrap();
        let card = &reply.hosts[0];
        assert_eq!(json!(card.diagnostic_code), code);
        assert!(card.configured_endpoint.is_none() && card.supported_actions.is_empty());
    }
}

#[test]
fn discovery_correlates_complete_bases_without_selecting_credentials() {
    use crate::connections::profiles::{Authentication, CredentialState, ProfileView};
    let profile = |id: &str, endpoint: &str| ProfileView {
        id: id.into(),
        revision: 1,
        name: id.into(),
        endpoint: endpoint.into(),
        authentication: Authentication::Bearer,
        ca_pem: None,
        credential_state: CredentialState::Stored,
    };
    let mut reply =
        wire::agent_discovery(&discovery_fixture("HTTPS://EXAMPLE.org:443/Team/mcp/"), 0).unwrap();
    reply.correlate(
        &[
            profile("wrong", "https://example.org/team/mcp/"),
            profile("short", "https://example.org/Team/"),
            profile("a", "https://example.org/Team/mcp/"),
            profile("b", "https://example.org/Team/mcp/"),
        ],
        Some("b"),
    );
    assert_eq!(reply.hosts[0].matched_profile_ids, ["a", "b"]);
    assert_eq!(
        reply.hosts[0].service_relation,
        AgentServiceRelation::ActiveService
    );
    for (base, alias) in [
        ("http://localhost:9000/Team", true),
        ("http://localhost:9000/team", false),
        ("http://localhost/Team", false),
        ("https://localhost:9000/Team", false),
    ] {
        let mut reply = wire::agent_discovery(&discovery_fixture(base), 0).unwrap();
        reply.correlate(&[profile("a", "http://127.0.0.1:9000/Team/")], Some("a"));
        assert!(reply.hosts[0].matched_profile_ids.is_empty());
        assert_eq!(
            reply.hosts[0].service_relation,
            AgentServiceRelation::OtherService
        );
        assert_eq!(
            reply.hosts[0].endpoint_match_kind,
            alias.then_some(AgentEndpointMatch::LoopbackAlias)
        );
    }
}

#[tokio::test]
async fn discovery_shares_only_equivalent_reads_and_reserves_control_slots() {
    let fixture = Fixture::new();
    fs::remove_file(fixture.support.join("target.json")).unwrap();
    let host = fixture.host();
    let _ordinary = (0..4)
        .map(|_| host.enter(OpsAction::Inspect).unwrap())
        .collect::<Vec<_>>();
    let read = |refresh_host_versions| {
        host.agent_discover(AgentDiscoverInput {
            refresh_host_versions,
        })
    };
    let (one, two, manual, control) = tokio::join!(read(false), read(false), read(true), async {
        (
            host.enter(OpsAction::OperationStatus),
            host.enter(OpsAction::Cancel),
        )
    });
    assert!(one.unwrap().hosts.is_empty());
    assert!(two.is_ok() && manual.is_ok() && control.0.is_ok() && control.1.is_ok());
    let reads = fs::read_to_string(fixture.support.join("reads")).unwrap();
    let mut flags = reads.lines().collect::<Vec<_>>();
    flags.sort();
    assert_eq!(flags, ["False", "True"]);
    fs::write(fixture.support.join("bundle/entry.py"), "changed").unwrap();
    assert_eq!(
        read(false).await.unwrap_err(),
        OpsBridgeError::IntegrityFailure
    );
}

#[tokio::test]
async fn discovery_timeout_is_shared_and_does_not_block_cancel() {
    let fixture = Fixture::new();
    fixture.behavior("slow");
    let mut host = fixture.host();
    Arc::get_mut(&mut host.0).unwrap().deadline = Some(Duration::from_millis(250));
    let read = || {
        host.agent_discover(AgentDiscoverInput {
            refresh_host_versions: false,
        })
    };
    let (first, second) = tokio::join!(read(), read());
    assert_eq!(first.unwrap_err(), OpsBridgeError::Timeout);
    assert_eq!(second.unwrap_err(), OpsBridgeError::Timeout);
    assert!(host.enter(OpsAction::Cancel).is_ok());
}

#[test]
#[ignore = "requires a prepared Python with Ops v2 installed"]
fn real_agent_discovery_without_a_server() {
    let dir = fixture_dir();
    let home = dir.path().join("home");
    fs::create_dir(&home).unwrap();
    private(&home);
    let python = PathBuf::from(
        std::env::var_os("POWERCONTEXT_OPS_TEST_PYTHON").expect("set explicit prepared Python"),
    );
    let host = OpsHost::new(None, None, None);
    assert_host_discovery(
        &host,
        trust::Launch {
            executable: python,
            args: ["-I", "-B", "-m", "powercontext.ops", "--host-only"]
                .map(String::from)
                .to_vec(),
            env: std::collections::BTreeMap::from([
                ("HOME".into(), home.to_str().unwrap().into()),
                ("PATH".into(), "/usr/bin:/bin:/usr/sbin:/sbin".into()),
            ]),
            cwd: dir.path().into(),
        },
    );
}

fn assert_host_discovery(host: &OpsHost, launch: trust::Launch) {
    let (value, code) = process::run(
        launch,
        request(
            OpsAction::AgentDiscover,
            json!({"hosts":["codex","minimax"],"refresh_host_versions":false}),
        ),
        Duration::from_secs(5),
        host.enter(OpsAction::AgentDiscover).unwrap(),
        |_| {},
    )
    .unwrap();
    let reply = wire::agent_discovery(&value, code).unwrap();
    assert_eq!(reply.hosts.len(), 2);
    assert!(reply.hosts.iter().all(|h| h.configured_endpoint.is_none()));
}

fn verify_input() -> AgentVerifyInput {
    let frame = discovery_fixture("https://service.example/Team-a");
    let card = wire::agent_discovery(&frame, 0).unwrap().hosts.remove(0);
    AgentVerifyInput {
        host_id: card.host_id,
        instance_ref: card.instance_ref.unwrap(),
        endpoint_digest: card.endpoint_digest,
        probe_native_mcp: true,
        probe_server: true,
    }
}

#[tokio::test]
async fn agent_verify_binds_reply_to_target_and_accepts_only_structured_checks() {
    let fixture = Fixture::new();
    fs::remove_file(fixture.support.join("target.json")).unwrap();
    let host = fixture.host();
    let mut forged = verify_input();
    forged.instance_ref = "/other".into();
    assert_eq!(
        host.agent_verify(forged).await.unwrap_err(),
        OpsBridgeError::InvalidInput
    );
    for binding in [
        "https://service.example/Team-a".into(),
        "A".repeat(64),
        "a".repeat(63),
        trust::sha256(b"https://service.example/Team-b"),
    ] {
        let mut stale = verify_input();
        stale.endpoint_digest = binding;
        assert_eq!(
            host.agent_verify(stale).await.unwrap_err(),
            OpsBridgeError::InvalidInput
        );
    }
    assert!(!fixture.support.join("verifying").exists());
    let reply = host.agent_verify(verify_input()).await.unwrap();
    assert_eq!(reply.checks[5].count, Some(63));
    assert_eq!(
        reply.checks.last().unwrap().code,
        AgentCheckCode::McpAnonymous
    );
    fixture.behavior("accepted");
    let reply = host.agent_verify(verify_input()).await.unwrap();
    assert_eq!(
        reply.checks.last().unwrap().code,
        AgentCheckCode::McpAuthorized
    );
    for (behavior, diagnostic) in [
        ("mcp_unauthorized", AgentCheckCode::McpUnauthorized),
        ("mcp_forbidden", AgentCheckCode::McpForbidden),
        ("mcp_unverified", AgentCheckCode::McpUnverified),
        ("offline", AgentCheckCode::ServerUnavailable),
    ] {
        fixture.behavior(behavior);
        let reply = host.agent_verify(verify_input()).await.unwrap();
        assert_eq!(reply.diagnostic_code, Some(diagnostic));
        assert!(!reply.checks.last().unwrap().ok);
    }
    for behavior in [
        "raw",
        "malformed",
        "missing",
        "stale",
        "wrong_auth",
        "configured",
        "private_header",
    ] {
        fixture.behavior(behavior);
        assert_eq!(
            host.agent_verify(verify_input()).await.unwrap_err(),
            OpsBridgeError::InvalidResponse
        );
    }
}

#[tokio::test]
async fn agent_verify_cancel_interrupts_only_the_active_verification() {
    let fixture = Fixture::new();
    fixture.behavior("slow");
    let host = fixture.host();
    let (result, ()) = tokio::join!(host.agent_verify(verify_input()), async {
        let start = Instant::now();
        while !fixture.support.join("verifying").exists() {
            assert!(start.elapsed() < Duration::from_secs(5));
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert_eq!(
            host.agent_verify(verify_input()).await.unwrap_err(),
            OpsBridgeError::Busy
        );
        let mut unrelated = verify_input();
        unrelated.host_id = AgentHostId::Minimax;
        host.cancel_agent_verify(unrelated).unwrap();
        let mut old_card = verify_input();
        old_card.endpoint_digest = trust::sha256(b"https://service.example/Team-b");
        host.cancel_agent_verify(old_card).unwrap();
        assert_eq!(
            host.agent_verify(verify_input()).await.unwrap_err(),
            OpsBridgeError::Busy
        );
        assert!(host.enter(OpsAction::Cancel).is_ok());
        host.cancel_agent_verify(verify_input()).unwrap();
    });
    assert_eq!(result.unwrap_err(), OpsBridgeError::ShuttingDown);
    let start = Instant::now();
    while !fixture.support.join("stopped").exists() {
        assert!(start.elapsed() < Duration::from_secs(3));
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

#[tokio::test]
async fn agent_verify_enforces_the_overall_deadline() {
    let fixture = Fixture::new();
    fixture.behavior("slow");
    let mut host = fixture.host();
    Arc::get_mut(&mut host.0).unwrap().deadline = Some(Duration::from_millis(250));
    assert_eq!(
        host.agent_verify(verify_input()).await.unwrap_err(),
        OpsBridgeError::Timeout
    );
    host.shutdown();
}

#[tokio::test]
async fn packaged_discovery_verifies_in_place_without_provisioning_a_server_copy() {
    let fixture = Fixture::new();
    fs::remove_file(fixture.support.join("target.json")).unwrap();
    let source = fixture.resources.join("ops");
    fs::rename(fixture.support.join("bundle"), &source).unwrap();
    let host = fixture.host();
    let read = || {
        host.agent_discover(AgentDiscoverInput {
            refresh_host_versions: false,
        })
    };
    assert!(read().await.unwrap().hosts.is_empty());
    assert!(fixture.support.join("reads").is_file());
    assert!(!fixture.support.join("bundles").exists());
    // A repeated read must check contents, even when size and mtime match.
    let entry = source.join("entry.py");
    let modified = entry.metadata().unwrap().modified().unwrap();
    let mut contents = fs::read(&entry).unwrap();
    contents[0] ^= 1;
    fs::write(&entry, contents).unwrap();
    fs::File::options()
        .write(true)
        .open(&entry)
        .unwrap()
        .set_modified(modified)
        .unwrap();
    assert_eq!(read().await.unwrap_err(), OpsBridgeError::IntegrityFailure);
}
