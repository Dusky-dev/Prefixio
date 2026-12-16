import { callable, definePlugin, Field, TextField, DialogButton, Router } from '@steambrew/client';
import { useEffect, useState } from 'react';

// How long to wait after a game exits before moving prefixes, so Steam Cloud
// can finish uploading saves from the prefix first.
const EXIT_DELAY_MS = 2 * 60 * 1000;
const STARTUP_DELAY_MS = 60 * 1000;
const PERIODIC_MS = 15 * 60 * 1000;
const RETRY_MS = 2 * 60 * 1000;
// A launch counts as "in progress" until Steam lists the game as running, or this long.
const LAUNCH_GRACE_MS = 5 * 60 * 1000;

// Backend (backend/main.lua) calls. Millennium passes the arguments to Lua in
// alphabetical order of their names, so they are prefixed a_, b_ to fix the order.
const backend = {
	get_settings: callable<[], string>('get_settings'),
	get_status: callable<[], string>('get_status'),
	get_diagnostics: callable<[], string>('get_diagnostics'),
	save_settings: callable<[{ a_dest: string; b_script: string }], string>('save_settings'),
	start_pass: callable<[{ a_skip_json: string; b_apply: boolean }], string>('start_pass'),
};

const log = (...a: unknown[]) => console.log('[steam-prefixes]', ...a);

// Non-Steam shortcuts can arrive as a 64-bit game ID; the prefix folder uses the
// 32-bit app ID in its top half.
function toAppId(id: string | number): string | null {
	try {
		let n = BigInt(id);
		if (n > 0xffffffffn) n >>= 32n;
		return n > 0n ? n.toString() : null;
	} catch {
		return null;
	}
}

const launching = new Map<string, number>(); // appid -> expiry time
const running = new Set<string>(); // from lifetime notifications

function busyApps(): string[] {
	const now = Date.now();
	const ids = new Set<string>(running);
	for (const [id, until] of launching) {
		if (until < now) launching.delete(id);
		else ids.add(id);
	}
	try {
		for (const app of Router?.RunningApps ?? []) {
			const id = toAppId(app.appid);
			if (id) ids.add(id);
		}
	} catch (e) {
		log('could not read running apps', e);
	}
	return [...ids];
}

// A shortcut's lifetime notification has app ID 0, so "some game is running"
// is tracked separately from the IDs.
let unknownRunning = 0;

let timer: ReturnType<typeof setTimeout> | undefined;
function schedule(ms: number, why: string) {
	if (timer) clearTimeout(timer);
	log(`next run in ${Math.round(ms / 1000)}s (${why})`);
	timer = setTimeout(runPass, ms);
}

async function runPass() {
	timer = undefined;
	const busy = busyApps();
	if (busy.length > 0 || unknownRunning > 0) {
		// Moving while a game runs is safe for other prefixes, but a big copy can
		// make the game stutter, so wait until nothing is running.
		schedule(RETRY_MS, `games running: ${busy.join(', ') || 'non-Steam game'}`);
		return;
	}
	const reply = JSON.parse(await backend.start_pass({ a_skip_json: JSON.stringify(busy), b_apply: true }));
	if (!reply.started) {
		log('not started:', reply.reason);
		if (reply.reason?.includes('in progress')) schedule(RETRY_MS, 'previous run still going');
		return;
	}
	schedule(PERIODIC_MS, 'periodic check');
}

function hookSteam() {
	SteamClient.GameSessions.RegisterForAppLifetimeNotifications((n) => {
		const id = n.unAppID ? String(n.unAppID) : null;
		if (n.bRunning) {
			if (id) {
				running.add(id);
				launching.delete(id);
			} else unknownRunning++;
			if (timer) clearTimeout(timer);
			timer = undefined;
			log('game started', id ?? '(non-Steam)');
		} else {
			if (id) running.delete(id);
			else unknownRunning = Math.max(0, unknownRunning - 1);
			log('game exited', id ?? '(non-Steam)');
			schedule(EXIT_DELAY_MS, 'a game exited');
		}
	});

	SteamClient.Apps.RegisterForGameActionStart((_actionId, appId, action) => {
		if (action !== 'LaunchApp') return;
		const id = toAppId(appId);
		if (id) launching.set(id, Date.now() + LAUNCH_GRACE_MS);
	});

	schedule(STARTUP_DELAY_MS, 'Steam started');
}

const SettingsContent = () => {
	const [dest, setDest] = useState('');
	const [script, setScript] = useState('');
	const [found, setFound] = useState(true);
	const [pythonError, setPythonError] = useState('');
	const [diag, setDiag] = useState('');
	const [timerInstalled, setTimerInstalled] = useState(true);
	const [savedDest, setSavedDest] = useState('');
	const [status, setStatus] = useState<{ running: boolean; log: string }>({ running: false, log: '' });
	const [note, setNote] = useState('');

	const load = async () => {
		const s = JSON.parse(await backend.get_settings());
		setDest(s.dest);
		setSavedDest(s.dest);
		setScript(s.script);
		setFound(s.script_found);
		setPythonError(s.python_error || '');
		setTimerInstalled(s.timer_installed);
	};

	useEffect(() => {
		load();
		const poll = async () => setStatus(JSON.parse(await backend.get_status()));
		poll();
		const t = setInterval(poll, 2000);
		return () => clearInterval(t);
	}, []);

	const [saving, setSaving] = useState(false);
	const save = async () => {
		setSaving(true);
		setNote('Saving…');
		try {
			const reply = JSON.parse(await backend.save_settings({ a_dest: dest.trim(), b_script: script.trim() }));
			setNote(reply.message || (reply.ok ? 'Saved.' : 'Not saved.'));
			if (reply.ok) await load();
		} finally {
			setSaving(false);
		}
	};

	const browse = async () => {
		try {
			const picked = await SteamClient.System.OpenFileDialog({
				bChooseDirectory: true,
				strTitle: 'Choose the prefix folder',
				strInitialFile: dest,
			});
			if (typeof picked === 'string' && picked) setDest(picked);
		} catch {
			// closed without choosing
		}
	};

	const start = async (apply: boolean) => {
		const busy = busyApps();
		if (apply && (busy.length > 0 || unknownRunning > 0)) {
			setNote('A game is running. Close it first; the plugin will also run on its own after it exits.');
			return;
		}
		const reply = JSON.parse(await backend.start_pass({ a_skip_json: JSON.stringify(busy), b_apply: apply }));
		setNote(reply.started ? (apply ? 'Moving started.' : 'Preview started.') : `Not started: ${reply.reason}`);
	};

	return (
		<>
			{pythonError && (
				<Field label="Python not found" description={pythonError} />
			)}
			<TextField
				label="Prefix folder"
				description="Shared with the systemd timer: saving a new folder re-runs the script's --install, so both use it. Prefixes already moved stay where they are and keep working; only new ones go to the new folder."
				value={dest}
				onChange={(e) => setDest(e.target.value)}
			/>
			<Field label="Choose folder">
				<DialogButton onClick={browse}>Browse…</DialogButton>
			</Field>
			<TextField
				label="steam-prefixes.py location"
				description={found ? undefined : 'Not found here. Install the script first (see the install steps).'}
				value={script}
				onChange={(e) => setScript(e.target.value)}
			/>
			<Field
				label="Save"
				description={
					!timerInstalled
						? 'The timer is not set up yet. Saving sets it up for this folder, so prefixes also move while Steam is closed.'
						: dest.trim() !== savedDest
							? 'Not saved yet.'
							: undefined
				}
			>
				<DialogButton disabled={saving || status.running} onClick={save}>
					Save
				</DialogButton>
			</Field>
			<Field
				label="Run now"
				description="Preview lists what would move. Move does it, skipping running games. It also runs on its own when Steam starts, 2 minutes after a game exits, and every 15 minutes."
			>
				<DialogButton disabled={status.running} onClick={() => start(false)}>
					Preview
				</DialogButton>
				<DialogButton disabled={status.running} onClick={() => start(true)}>
					Move
				</DialogButton>
			</Field>
			{note && (
				<Field childrenLayout="below">
					<pre style={{ whiteSpace: 'pre-wrap', fontSize: '12px', margin: 0 }}>{note}</pre>
				</Field>
			)}
			<Field label="Diagnostics" description="What the plugin sees from inside Steam. Useful when reporting a problem.">
				<DialogButton onClick={async () => setDiag(await backend.get_diagnostics())}>Show</DialogButton>
			</Field>
			{diag && (
				<Field childrenLayout="below">
					<pre style={{ whiteSpace: 'pre-wrap', fontSize: '12px', margin: 0, userSelect: 'text' }}>{diag}</pre>
				</Field>
			)}
			<Field label={status.running ? 'Running…' : 'Last run'} childrenLayout="below">
				<pre style={{ whiteSpace: 'pre-wrap', fontSize: '12px', maxHeight: '300px', overflowY: 'auto', margin: 0 }}>
					{status.log || 'No runs yet.'}
				</pre>
			</Field>
		</>
	);
};

export default definePlugin(() => {
	try {
		hookSteam();
	} catch (e) {
		console.error('[steam-prefixes] could not hook Steam events', e);
	}
	// Millennium only lists a settings page for a plugin that returns all three of
	// title, icon and content (title is missing from @steambrew/client's Plugin type,
	// so it is built as a separate object to get past the type check).
	const panel = {
		title: 'Steam Prefixes',
		icon: <span>📁</span>,
		content: <SettingsContent />,
	};
	log('loaded, settings page registered');
	return panel;
});
