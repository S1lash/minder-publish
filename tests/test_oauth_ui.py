"""OAuth preference controls and owner confirmation keep authority on the server."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_owner_confirmation_uses_session_login_and_clears_password_after_submit():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for owner confirmation checks")
    module = Path(__file__).parents[1] / "src/minder_publish/server/web/reauth.js"
    script = r'''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {confirmOwner}=await import(pathToFileURL(process.argv[2]));
let modal,submitted=[],removed=false;
const node=props=>({hidden:true,dataset:{},attributes:{},focus(){},setAttribute(name,value){this.attributes[name]=value;},getAttribute(name){return this.attributes[name]??null;},removeAttribute(name){delete this.attributes[name];},addEventListener(name,listener){this[name]=listener;},...props});
const password=node({value:'fixture-only password'}),submit={disabled:false},alert=node({id:'owner-confirm-error'});
const fieldAlert=node({id:'owner-confirm-field-error'});
const form={elements:{password,username:{value:'tampered field'}},reportValidity:()=>true,
 querySelector:()=>submit,addEventListener(name,callback){this[name]=callback;}};
globalThis.document={createElement:()=>modal={setAttribute(){},
 querySelector:selector=>selector==='form'?form:selector==='#owner-confirm-error'?alert:selector==='#owner-confirm-field-error'?fieldAlert:{addEventListener(){}},
 addEventListener(){},showModal(){},close(){},remove(){removed=true;}},body:{append(){}},documentElement:{lang:'en'}};
alert.ownerDocument={createElement:()=>node({})};
alert.append=()=>{};
const session={username:'known" owner<&',authenticated:true};
const escape=value=>String(value).replaceAll('&','&amp;').replaceAll('"','&quot;').replaceAll('<','&lt;');
let response;
const pending=confirmOwner({session,getSession:()=>session,t:value=>value,escape,
 request:async(...args)=>{submitted.push(args);if(response)throw response;return {recent_auth:true};}});
assert.match(modal.innerHTML, /name="username" type="text" autocomplete="username" value="known&quot; owner&lt;&amp;" readonly/);
assert.match(modal.innerHTML, /for="owner-confirm-username"/);
assert.match(modal.innerHTML, /name="password" type="password" autocomplete="current-password"/);
assert.match(modal.innerHTML, /method="post" action="\/api\/v1\/auth\/reauth"/);
response={status:401,code:'invalid_credentials',message:'INTERNAL DIAGNOSTIC'};
await form.submit({preventDefault(){}});
assert.equal(fieldAlert.textContent,'Incorrect owner password. Try again.');
assert.equal(password.attributes['aria-invalid'],'true');
assert.equal(password.attributes['aria-describedby'],fieldAlert.id);
assert.equal(alert.hidden,true);assert.equal(removed,false);assert.equal(password.value,'');
password.value='another fixture password';password.input();
assert.equal(fieldAlert.hidden,true);assert(!Object.hasOwn(password.attributes,'aria-invalid'));
response={status:429,message:'INTERNAL DIAGNOSTIC'};
await form.submit({preventDefault(){}});
assert.equal(alert.textContent,'Too many attempts. Try again later.');
assert.equal(fieldAlert.hidden,true);assert(!Object.hasOwn(password.attributes,'aria-invalid'));
password.value='final fixture password';response=null;
await form.submit({preventDefault(){}});
assert.deepEqual(await pending,{recent_auth:true});
assert.deepEqual(submitted,[['fixture-only password'],['another fixture password'],['final fixture password']]);
assert.equal(password.value,'');assert.equal(removed,true);assert.equal(session.recent_auth,true);
console.log('trusted login association, escaped markup, password-only request and clearing passed');
'''
    result = subprocess.run(
        [node, "--input-type=module", "-", str(module)], input=script,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_oauth_preferences_only_write_existing_theme_and_language_cookies():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for OAuth preference checks")
    module = Path(__file__).parents[1] / "src/minder_publish/server/web/oauth.js"
    script = r'''
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync(process.argv[2],'utf8');let writes=[],reloads=0;
const controls={hidden:true,addEventListener(name,callback){this[name]=callback;},querySelectorAll:()=>[]};
vm.runInNewContext(source,{document:{querySelector:()=>controls,addEventListener(){}},
 window:{PublishPreferences:{write:(...args)=>writes.push(args)}},location:{reload:()=>reloads++}});
assert.equal(controls.hidden,false);
const choose=(name,value)=>controls.click({target:{closest:()=>({dataset:{oauthPreference:name},value})}});
choose('mp_theme','dark');choose('mp_lang','fr');choose('owner_cookie','attacker');
assert.deepEqual(writes,[['mp_theme','dark'],['mp_lang','fr']]);assert.equal(reloads,2);
console.log('only theme/language cookies changed; no auth transport or target override');
'''
    result = subprocess.run(
        [node, "-", str(module)], input=script,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
