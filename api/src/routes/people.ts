/**
 * people.ts — People CRUD + connections + project links + activity.
 */

import { Router, type Request, type Response } from 'express';
import { queryDb, execDb, execDbStrict, inTransaction } from '../lib/db.js';
import { goalsOpenForPerson, openGoalsForPerson } from '../services/goals-ledger.js';
import { loadConfig } from '../lib/config.js';
import { actingAgent, principal, tenantScope } from '../lib/principal.js';
import { tenantFilter, sortColumn } from '../lib/sqlScope.js';

// ORDER BY column must come from a closed set (the real columns of `people`); unknown -> 400.
const PEOPLE_SORTABLE = new Set(['id','tenant_id','name','aliases','title','company','email','phone',
  'linkedin','facebook','instagram','website','relationship','source','context','goals','beliefs',
  'environment','situation','pipeline_id','stage_id','company_slugs','resolved','created_at','updated_at',
  'channels','recording_ids','thread_ids','phones','emails','first_contact','last_contact','merged_into']);

const router = Router();

// No principal, no people (ARTURO-V3 P0.1, R18). With an authenticating proxy declared, a request it did not identify
// gets 401 here, before any route: getTenantScope below would otherwise fall back to the configured operator.
router.use((req: Request, res: Response, next) => {
  if (!principal(req)) { res.status(401).json({ error: 'identity required' }); return; }
  next();
});

// Parse a stored JSON-array TEXT column (aliases, company_slugs) into an array.
function jsonArray(v: unknown): string[] {
  if (Array.isArray(v)) return v.map((item) => String(item));
  if (typeof v !== 'string' || !v) return [];
  try { const a = JSON.parse(v); return Array.isArray(a) ? a.map((item) => String(item)) : []; } catch { return []; }
}

const PERSON_ARRAYS = ['aliases', 'channels', 'recording_ids', 'thread_ids', 'phones', 'emails', 'company_slugs'] as const;

function textList(v: unknown): string[] {
  const src = Array.isArray(v) ? v : (v == null || v === '' ? [] : [v]);
  const out: string[] = [];
  for (const item of src) {
    if (item == null) continue;
    const s = String(item).trim();
    if (s) out.push(s);
  }
  return out;
}

/** Digits with a leading +. Empty when the value has no digits. */
function normPhone(v: unknown): string {
  const digits = String(v ?? '').replace(/\D/g, '');
  return digits ? `+${digits}` : '';
}

function normEmail(v: unknown): string {
  return String(v ?? '').trim().toLowerCase();
}

function dedupe(values: string[], key: (s: string) => string): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const value of values) {
    const k = key(value);
    if (!k || seen.has(k)) continue;
    seen.add(k);
    out.push(value);
  }
  return out;
}

function dedupePhones(v: unknown): string[] { return dedupe(textList(v), normPhone); }
function dedupeEmails(v: unknown): string[] { return dedupe(textList(v), normEmail); }
function dedupeExact(v: unknown): string[] { return dedupe(textList(v), (s) => s); }

function shapePerson(p: any): any {
  if (!p || typeof p !== 'object') return p;
  for (const field of PERSON_ARRAYS) p[field] = jsonArray(p[field]);
  p.resolved = p.resolved == null ? true : !!p.resolved;
  return p;
}

function queryText(v: unknown): string {
  if (Array.isArray(v)) return queryText(v[0]);
  return typeof v === 'string' ? v : '';
}

function handleMatch(p: any, kind: 'phone' | 'email', want: string): boolean {
  if (!want || p.merged_into) return false;
  const norm = kind === 'phone' ? normPhone : normEmail;
  const scalar = kind === 'phone' ? p.phone : p.email;
  const arr = kind === 'phone' ? p.phones : p.emails;
  if (scalar && norm(scalar) === want) return true;
  return jsonArray(arr).some((item) => norm(item) === want);
}

function earlierIso(a: unknown, b: unknown): string | null {
  const left = a ? String(a) : '';
  const right = b ? String(b) : '';
  if (!left) return right || null;
  if (!right) return left;
  return left <= right ? left : right;
}

function laterIso(a: unknown, b: unknown): string | null {
  const left = a ? String(a) : '';
  const right = b ? String(b) : '';
  if (!left) return right || null;
  if (!right) return left;
  return left >= right ? left : right;
}

/**
 * A scalar write replaces only the first slot. The rest of the stored array stays,
 * deduped on the normalised value. An empty scalar removes just that first slot.
 * An array write replaces the whole list.
 */
function placeScalarFirst(existing: unknown, scalar: unknown, kind: 'phone' | 'email'): string[] {
  const norm = kind === 'phone' ? normPhone : normEmail;
  const dedupeKind = kind === 'phone' ? dedupePhones : dedupeEmails;
  const rest = dedupeKind(jsonArray(existing));
  if (scalar == null || String(scalar).trim() === '') return rest.slice(1);
  const raw = String(scalar).trim();
  const key = norm(raw);
  if (!key) return rest;
  return [raw, ...rest.filter((value) => norm(value) !== key)];
}

function mirrorHandles(body: any, existing?: any): any {
  const next = { ...body };
  if ('phones' in body) {
    next.phones = dedupePhones(body.phones);
    next.phone = next.phones[0] ?? null;
  } else if ('phone' in body) {
    next.phones = placeScalarFirst(existing?.phones, body.phone, 'phone');
    next.phone = next.phones[0] ?? null;
  }
  if ('emails' in body) {
    next.emails = dedupeEmails(body.emails);
    next.email = next.emails[0] ?? null;
  } else if ('email' in body) {
    next.emails = placeScalarFirst(existing?.emails, body.email, 'email');
    next.email = next.emails[0] ?? null;
  }
  return next;
}

function getTenantScope(req: any) {
  const { isAdmin: _isAdmin, clientScope } = tenantScope(req);
  const role = _isAdmin ? 'admin' : '';
  const username = actingAgent(req) || loadConfig().operatorId;
  return { isAdmin: role === 'admin', clientScope: role === 'admin' ? null : clientScope, username };
}

/** The caller may see rows of this tenant: an admin sees every tenant, anyone else only its own scope. */
function tenantVisible(scope: ReturnType<typeof getTenantScope>, tenantId: unknown): boolean {
  return scope.isAdmin || String(tenantId) === String(scope.clientScope || scope.username);
}

/** The person row when the caller may see it; else answers 404 (the same as a missing id, so another tenant's record
 *  does not leak its existence) and returns null. Every route that takes a person id goes through this. */
function personInScope(req: Request, res: Response, id: string): any | null {
  const rows = queryDb('SELECT * FROM people WHERE id = ?', [id]);
  if (!rows.length || !tenantVisible(getTenantScope(req), rows[0].tenant_id)) {
    res.status(404).json({ error: 'Not found' });
    return null;
  }
  return rows[0];
}

function nanoid(prefix: string): string {
  return prefix + '_' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
}

// ── List people ─────────────────────────────────────────────────

router.get('/', (req: Request, res: Response) => {
  const scope = getTenantScope(req);
  const tf = tenantFilter(scope, 'p.tenant_id');   // bound, never interpolated — lib/sqlScope.ts
  const conds: string[] = ['1=1' + tf.sql];
  const params: any[] = [...tf.params];

  if (req.query.relationship) { conds.push('p.relationship = ?'); params.push(req.query.relationship); }
  if (req.query.project) { conds.push("p.id IN (SELECT person_id FROM person_projects WHERE project_id = ?)"); params.push(req.query.project); }
  if (req.query.search) {
    conds.push("(p.name LIKE ? OR p.title LIKE ? OR p.company LIKE ? OR p.context LIKE ?)");
    const s = `%${req.query.search}%`;
    params.push(s, s, s, s);
  }
  if (req.query.include_merged !== '1') conds.push('p.merged_into IS NULL');

  const sort = sortColumn(req.query.sort, PEOPLE_SORTABLE, 'name');
  if (!sort) { res.status(400).json({ error: 'unknown sort column' }); return; }
  const dir = (req.query.dir as string) === 'desc' ? 'DESC' : 'ASC';
  const w = conds.join(' AND ');

  let people = queryDb(`SELECT p.* FROM people p WHERE ${w} ORDER BY p.${sort} ${dir}`, params);

  // CRM P0 additive: resolved company link filter (post-filter; company_slugs is
  // a JSON-array TEXT col, and the table is small). §4.2 company_slug filter.
  const companySlug = req.query.company_slug as string | undefined;
  if (companySlug) people = people.filter((p) => jsonArray(p.company_slugs).includes(companySlug));

  // Normalised handle lookup. Both params means both must match. A tombstoned
  // row (merged_into set) is not a lookup hit. Exact match after normalisation.
  if ('phone' in req.query) {
    const want = normPhone(queryText(req.query.phone));
    people = people.filter((p) => handleMatch(p, 'phone', want));
  }
  if ('email' in req.query) {
    const want = normEmail(queryText(req.query.email));
    people = people.filter((p) => handleMatch(p, 'email', want));
  }

  // Attach project links, connection count, pipeline/stage names, + CRM P0 spine joins.
  for (const p of people) {
    p.projects = queryDb('SELECT project_id, role FROM person_projects WHERE person_id = ?', [p.id]);
    const conns = queryDb(
      'SELECT COUNT(*) as count FROM person_connections WHERE person_a = ? OR person_b = ?',
      [p.id, p.id]
    );
    p.connection_count = conns.length ? conns[0].count : 0;
    // Pipeline info
    if (p.pipeline_id) {
      const pl = queryDb('SELECT name, color FROM pipelines WHERE id = ?', [p.pipeline_id]);
      p.pipeline_name = pl.length ? pl[0].name : null;
      p.pipeline_color = pl.length ? pl[0].color : null;
    }
    if (p.stage_id) {
      const st = queryDb('SELECT name FROM pipeline_stages WHERE id = ?', [p.stage_id]);
      p.stage_name = st.length ? st[0].name : null;
    }
    // CRM P0 spine (§4.1): resolved company slug(s), lead-vs-resolved flag, and
    // the open-goals roll-up joined from the ledger on the person id (0 until the
    // miner seeds the ledger — the join is live + safe meanwhile).
    shapePerson(p);
    p.goals_open = goalsOpenForPerson(p.id);
  }

  // §4.2 has_goals filter (applied after the roll-up).
  if (req.query.has_goals === '1' || req.query.has_goals === 'true') {
    people = people.filter((p) => (p.goals_open || 0) > 0);
  }

  res.json({ people, total: people.length });
});

// ── Get single person with full detail ──────────────────────────

router.get('/:id', (req: Request, res: Response) => {
  const person = personInScope(req, res, String(req.params.id));
  if (!person) return;
  const scope = getTenantScope(req);

  // Projects
  person.projects = queryDb('SELECT project_id, role FROM person_projects WHERE person_id = ?', [person.id]);

  // Connections (both directions)
  const rawConns = queryDb(
    `SELECT c.*,
       CASE WHEN c.person_a = ? THEN c.person_b ELSE c.person_a END as other_id
     FROM person_connections c
     WHERE c.person_a = ? OR c.person_b = ?`,
    [person.id, person.id, person.id]
  );
  person.connections = [];
  for (const c of rawConns) {
    const other = queryDb('SELECT id, tenant_id, name, title, company, relationship FROM people WHERE id = ?', [c.other_id]);
    if (other.length && tenantVisible(scope, other[0].tenant_id)) {   // never name another tenant's person
      delete other[0].tenant_id;
      person.connections.push({
        ...c,
        other: other[0],
      });
    }
  }

  // Activity
  person.activity = queryDb(
    'SELECT * FROM person_activity WHERE person_id = ? ORDER BY created_at DESC LIMIT 20',
    [person.id]
  );

  // CRM P0 spine (§4.2): resolved company link(s) + open goals concerning this
  // person (from the ledger; empty until the miner seeds it).
  shapePerson(person);
  person.goals = openGoalsForPerson(person.id);
  person.goals_open = person.goals.length;

  res.json(person);
});

// ── Create person ───────────────────────────────────────────────

router.post('/', (req: Request, res: Response) => {
  const scope = getTenantScope(req);
  const b = req.body;
  if (!b.name) { res.status(400).json({ error: 'name required' }); return; }

  const id = nanoid('person');
  const tenantId = scope.isAdmin ? (b.tenant_id || loadConfig().operatorId) : (scope.clientScope || scope.username);
  const now = new Date().toISOString();
  const handles = mirrorHandles(b);

  execDb(`INSERT INTO people (id, tenant_id, name, aliases, title, company, email, phone, linkedin, facebook, instagram, website, relationship, source, context, goals, beliefs, environment, situation, channels, recording_ids, thread_ids, phones, emails, first_contact, last_contact, created_at, updated_at)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
    [id, tenantId, b.name, JSON.stringify(dedupeExact(b.aliases)),
     b.title || null, b.company || null, handles.email ?? null, handles.phone ?? null,
     b.linkedin || null, b.facebook || null, b.instagram || null, b.website || null,
     b.relationship || 'contact', b.source || 'dashboard', b.context || null,
     b.goals || null, b.beliefs || null, b.environment || null, b.situation || null,
     JSON.stringify(dedupeExact(b.channels)), JSON.stringify(dedupeExact(b.recording_ids)),
     JSON.stringify(dedupeExact(b.thread_ids)), JSON.stringify(handles.phones ?? []),
     JSON.stringify(handles.emails ?? []),
     b.first_contact ? String(b.first_contact) : null, b.last_contact ? String(b.last_contact) : null,
     now, now]);

  // Link to projects if provided
  if (b.projects && Array.isArray(b.projects)) {
    for (const p of b.projects) {
      const projId = typeof p === 'string' ? p : p.project_id;
      const role = typeof p === 'string' ? null : p.role;
      execDb('INSERT OR IGNORE INTO person_projects (person_id, project_id, role) VALUES (?,?,?)', [id, projId, role]);
    }
  }

  execDb("INSERT INTO person_activity (person_id, type, summary, source, created_at) VALUES (?,'created',?,?,?)",
    [id, `Added ${b.name}`, scope.username, now]);

  const created = queryDb('SELECT * FROM people WHERE id = ?', [id]);
  res.json(shapePerson(created[0]) || { id, created: true });
});

// ── Update person ───────────────────────────────────────────────

router.patch('/:id', (req: Request, res: Response) => {
  const found = personInScope(req, res, String(req.params.id));
  if (!found) return;
  const existing = [found];

  const allowed = ['name','aliases','title','company','email','phone','linkedin','facebook','instagram',
    'website','relationship','context','goals','beliefs','environment','situation','last_contact','source',
    'pipeline_id','stage_id','channels','recording_ids','thread_ids','phones','emails','first_contact'];
  const arrays = new Set(['aliases','channels','recording_ids','thread_ids','phones','emails']);
  const body = mirrorHandles(req.body, existing[0]);
  const sets: string[] = [];
  const params: any[] = [];

  for (const f of allowed) {
    if (f in body) {
      sets.push(`${f} = ?`);
      if (arrays.has(f)) {
        const encoded = f === 'phones' ? dedupePhones(body[f]) : f === 'emails' ? dedupeEmails(body[f]) : dedupeExact(body[f]);
        params.push(JSON.stringify(encoded));
      } else {
        params.push(body[f] === '' ? null : body[f]);
      }
    }
  }
  if (!sets.length) { res.json({ updated: false }); return; }
  sets.push('updated_at = ?'); params.push(new Date().toISOString()); params.push(String(req.params.id));
  execDb(`UPDATE people SET ${sets.join(', ')} WHERE id = ?`, params);

  // Log stage transition
  if ('stage_id' in req.body && req.body.stage_id !== existing[0].stage_id) {
    const oldStage = queryDb('SELECT name FROM pipeline_stages WHERE id = ?', [existing[0].stage_id || '']);
    const newStage = queryDb('SELECT name FROM pipeline_stages WHERE id = ?', [req.body.stage_id || '']);
    const fromName = oldStage.length ? oldStage[0].name : 'none';
    const toName = newStage.length ? newStage[0].name : 'none';
    execDb("INSERT INTO person_activity (person_id, type, summary, source, created_at) VALUES (?,?,?,?,?)",
      [String(req.params.id), 'stage_change', `${fromName} → ${toName}`, 'dashboard', new Date().toISOString()]);
  }

  const updated = queryDb('SELECT * FROM people WHERE id = ?', [String(req.params.id)]);
  res.json(shapePerson(updated[0]) || { updated: true });
});

// ── Merge two people ────────────────────────────────────────────
// Union the arrays onto `keep`, move related rows, tombstone `drop`.

router.post('/merge', (req: Request, res: Response) => {
  const keep = typeof req.body?.keep === 'string' ? req.body.keep.trim() : '';
  const drop = typeof req.body?.drop === 'string' ? req.body.drop.trim() : '';
  if (!keep || !drop || keep === drop) {
    res.status(400).json({ error: 'keep and drop must be different ids' });
    return;
  }
  const rows = queryDb('SELECT * FROM people WHERE id IN (?, ?)', [keep, drop]);
  const keepRow = rows.find((r: any) => r.id === keep);
  const dropRow = rows.find((r: any) => r.id === drop);
  if (!keepRow || !dropRow) { res.status(404).json({ error: 'Not found' }); return; }
  if (keepRow.merged_into || dropRow.merged_into) {
    res.status(400).json({ error: 'cannot merge a tombstoned row' });
    return;
  }
  if (String(keepRow.tenant_id) !== String(dropRow.tenant_id)) {
    res.status(403).json({ error: 'cross-tenant merge' });
    return;
  }
  const scope = getTenantScope(req);
  if (!scope.isAdmin) {
    const allowedTenant = String(scope.clientScope || scope.username);
    if (String(keepRow.tenant_id) !== allowedTenant || String(dropRow.tenant_id) !== allowedTenant) {
      res.status(403).json({ error: 'outside tenant scope' });
      return;
    }
  }

  const phones = dedupePhones([
    ...jsonArray(keepRow.phones), ...(keepRow.phone ? [keepRow.phone] : []),
    ...jsonArray(dropRow.phones), ...(dropRow.phone ? [dropRow.phone] : []),
  ]);
  const emails = dedupeEmails([
    ...jsonArray(keepRow.emails), ...(keepRow.email ? [keepRow.email] : []),
    ...jsonArray(dropRow.emails), ...(dropRow.email ? [dropRow.email] : []),
  ]);
  const now = new Date().toISOString();
  try {
    inTransaction(() => {
      execDbStrict(`UPDATE people SET aliases = ?, channels = ?, recording_ids = ?, thread_ids = ?, phones = ?, emails = ?, phone = ?, email = ?, first_contact = ?, last_contact = ?, updated_at = ? WHERE id = ?`,
        [JSON.stringify(dedupeExact([...jsonArray(keepRow.aliases), ...jsonArray(dropRow.aliases)])),
         JSON.stringify(dedupeExact([...jsonArray(keepRow.channels), ...jsonArray(dropRow.channels)])),
         JSON.stringify(dedupeExact([...jsonArray(keepRow.recording_ids), ...jsonArray(dropRow.recording_ids)])),
         JSON.stringify(dedupeExact([...jsonArray(keepRow.thread_ids), ...jsonArray(dropRow.thread_ids)])),
         JSON.stringify(phones), JSON.stringify(emails), phones[0] ?? null, emails[0] ?? null,
         earlierIso(keepRow.first_contact, dropRow.first_contact),
         laterIso(keepRow.last_contact, dropRow.last_contact),
         now, keep]);

      execDbStrict('UPDATE person_connections SET person_a = ? WHERE person_a = ?', [keep, drop]);
      execDbStrict('UPDATE person_connections SET person_b = ? WHERE person_b = ?', [keep, drop]);
      execDbStrict('DELETE FROM person_connections WHERE person_a = ? AND person_b = ?', [keep, keep]);

      const keepProjects = new Set(queryDb('SELECT project_id FROM person_projects WHERE person_id = ?', [keep]).map((r: any) => r.project_id));
      for (const project of queryDb('SELECT project_id, role FROM person_projects WHERE person_id = ?', [drop])) {
        if (!keepProjects.has(project.project_id)) {
          execDbStrict('INSERT OR IGNORE INTO person_projects (person_id, project_id, role) VALUES (?,?,?)', [keep, project.project_id, project.role]);
        }
      }
      execDbStrict('DELETE FROM person_projects WHERE person_id = ?', [drop]);
      execDbStrict('UPDATE person_activity SET person_id = ? WHERE person_id = ?', [keep, drop]);
      execDbStrict('UPDATE people SET merged_into = ?, updated_at = ? WHERE id = ?', [keep, now, drop]);
    });
  } catch (e: any) {
    console.error(`[people] merge failed: ${e?.message || e}`);
    res.status(500).json({ error: 'merge failed' });
    return;
  }

  const updated = queryDb('SELECT * FROM people WHERE id = ?', [keep]);
  res.json(shapePerson(updated[0]) || { id: keep, merged: true });
});

// ── Delete person ───────────────────────────────────────────────

router.delete('/:id', (_req: Request, res: Response) => {
  if (!personInScope(_req, res, String(_req.params.id))) return;
  execDb('DELETE FROM person_projects WHERE person_id = ?', [String(_req.params.id)]);
  execDb('DELETE FROM person_connections WHERE person_a = ? OR person_b = ?', [String(_req.params.id), String(_req.params.id)]);
  execDb('DELETE FROM person_activity WHERE person_id = ?', [String(_req.params.id)]);
  execDb('DELETE FROM people WHERE id = ?', [String(_req.params.id)]);
  res.json({ deleted: true });
});

// ── Connections ─────────────────────────────────────────────────

router.post('/:id/connections', (req: Request, res: Response) => {
  const { other_id, relationship, context } = req.body;
  if (!other_id || !relationship) { res.status(400).json({ error: 'other_id and relationship required' }); return; }
  const person = personInScope(req, res, String(req.params.id));
  if (!person || !personInScope(req, res, String(other_id))) return;   // both ends must be the caller's to link
  const id = nanoid('conn');
  execDb(`INSERT INTO person_connections (id, tenant_id, person_a, person_b, relationship, context, created_at) VALUES (?,?,?,?,?,?,?)`,
    [id, person.tenant_id, String(req.params.id), other_id, relationship, context || null, new Date().toISOString()]);
  res.json({ id, created: true });
});

// ── Project links ───────────────────────────────────────────────

router.post('/:id/projects', (req: Request, res: Response) => {
  const { project_id, role } = req.body;
  if (!project_id) { res.status(400).json({ error: 'project_id required' }); return; }
  if (!personInScope(req, res, String(req.params.id))) return;
  execDb('INSERT OR IGNORE INTO person_projects (person_id, project_id, role) VALUES (?,?,?)',
    [String(req.params.id), project_id, role || null]);
  res.json({ linked: true });
});

// ── Activity ────────────────────────────────────────────────────

router.post('/:id/activity', (req: Request, res: Response) => {
  const scope = getTenantScope(req);
  const { type, summary } = req.body;
  if (!type || !summary) { res.status(400).json({ error: 'type and summary required' }); return; }
  if (!personInScope(req, res, String(req.params.id))) return;
  execDb("INSERT INTO person_activity (person_id, type, summary, source, created_at) VALUES (?,?,?,?,?)",
    [String(req.params.id), type, summary, scope.username, new Date().toISOString()]);
  res.json({ logged: true });
});

// ── Pipelines ───────────────────────────────────────────────────

// GET /api/people/pipelines — list all pipelines with stages + person counts
router.get('/pipelines/all', (req: Request, res: Response) => {
  const scope = getTenantScope(req);
  const tf = tenantFilter(scope, 'tenant_id');   // bound, never interpolated — lib/sqlScope.ts

  const pipelines = queryDb(`SELECT * FROM pipelines WHERE 1=1${tf.sql} ORDER BY sort_order`, tf.params);
  for (const p of pipelines) {
    p.stages = queryDb('SELECT * FROM pipeline_stages WHERE pipeline_id = ? ORDER BY sort_order', [p.id]);
    // Count people per stage
    for (const s of p.stages) {
      const count = queryDb('SELECT COUNT(*) as count FROM people WHERE stage_id = ?', [s.id]);
      s.person_count = count.length ? count[0].count : 0;
    }
    const totalCount = queryDb('SELECT COUNT(*) as count FROM people WHERE pipeline_id = ?', [p.id]);
    p.person_count = totalCount.length ? totalCount[0].count : 0;
  }

  res.json({ pipelines, total: pipelines.length });
});

// GET /api/people/pipelines/:id/people — people in a pipeline, grouped by stage
router.get('/pipelines/:id/people', (req: Request, res: Response) => {
  const pipelineId = String(req.params.id);
  const mergedSql = req.query.include_merged === '1' ? '' : ' AND merged_into IS NULL';
  const pipeline = queryDb('SELECT tenant_id FROM pipelines WHERE id = ?', [pipelineId]);
  const scope = getTenantScope(req);
  if (pipeline.length && !tenantVisible(scope, pipeline[0].tenant_id)) { res.status(404).json({ error: 'Not found' }); return; }
  const tf = tenantFilter(scope, 'tenant_id');   // and only the caller's people, whatever the pipeline row says
  const stages = queryDb('SELECT * FROM pipeline_stages WHERE pipeline_id = ? ORDER BY sort_order', [pipelineId]);

  const columns: any[] = [];
  for (const stage of stages) {
    const people = queryDb(
      `SELECT * FROM people WHERE pipeline_id = ? AND stage_id = ?${mergedSql}${tf.sql} ORDER BY name`,
      [pipelineId, stage.id, ...tf.params]
    );
    // Attach minimal project info
    for (const p of people) {
      p.projects = queryDb('SELECT project_id, role FROM person_projects WHERE person_id = ?', [p.id]);
      shapePerson(p);
    }
    columns.push({ stage, people });
  }

  // Also get unassigned (in pipeline but no stage)
  const unassigned = queryDb(
    `SELECT * FROM people WHERE pipeline_id = ? AND (stage_id IS NULL OR stage_id = ?)${mergedSql}${tf.sql}`,
    [pipelineId, '', ...tf.params]
  );
  for (const p of unassigned) shapePerson(p);

  res.json({ pipeline_id: pipelineId, columns, unassigned });
});

// POST /api/people/pipelines — create new pipeline (tenant-customizable)
router.post('/pipelines/create', (req: Request, res: Response) => {
  const scope = getTenantScope(req);
  const { name, stages, color } = req.body;
  if (!name) { res.status(400).json({ error: 'name required' }); return; }

  const id = nanoid('pipeline');
  const tenantId = scope.isAdmin ? (req.body.tenant_id || loadConfig().operatorId) : (scope.clientScope || scope.username);
  const now = new Date().toISOString();

  execDb('INSERT INTO pipelines (id, tenant_id, name, color, created_at) VALUES (?,?,?,?,?)',
    [id, tenantId, name, color || '#6b7280', now]);

  if (stages && Array.isArray(stages)) {
    for (let i = 0; i < stages.length; i++) {
      const sid = `${id}_s${i}`;
      execDb('INSERT INTO pipeline_stages (id, pipeline_id, tenant_id, name, sort_order, created_at) VALUES (?,?,?,?,?,?)',
        [sid, id, tenantId, stages[i], i, now]);
    }
  }

  res.json({ id, created: true });
});

export default router;
