// "Food Spotted!" report form.
//
// Flow:
//   1. User opens via the FAB (drag drops a pin + building hint, or tap = no
//      preset location). The header's "Report a sighting" button also opens
//      the modal with no preset location.
//   2. User fills in Event Name, Food, Building (searched against /buildings),
//      and optionally Room, Start / End time, and Notes. A dropped pin or a
//      recent geolocation fix can stand in for the building.
//   3. On Submit: POST /events/submit with exactly those fields. The backend
//      stores them as entered — no AI extraction — and only resolves a pin to
//      the building footprint it falls in.
//   4. On success: refresh the events list and pan the map to the new event.

import { useEffect, useRef, useState } from 'react';
import { API_BASE } from './api.js';

const DEFAULT_EVENT_HOURS = 3; // keep in sync with DEFAULT_EVENT_HOURS in backend/api.py

const FOOD_SUGGESTIONS = [
  'Pizza', 'Donuts', 'Cookies', 'Bagels', 'Sandwiches', 'Snacks', 'Coffee',
  'Boba', 'Ice cream', 'Tacos', 'Burgers', 'Fruit', 'Candy', 'Breakfast',
];

// Value for <input type="datetime-local"> in the browser's local time.
function toLocalInput(date) {
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

// datetime-local values carry no timezone; send them as absolute instants.
function localInputToIso(value) {
  return value ? new Date(value).toISOString() : null;
}

// FastAPI returns `detail` as a string for HTTPException and as a list for
// request validation errors.
function errorMessage(data) {
  const d = data?.detail;
  if (typeof d === 'string') return d;
  if (Array.isArray(d) && d.length) {
    const field = d[0].loc?.[d[0].loc.length - 1];
    return field ? `${String(field).replace('_', ' ')}: ${d[0].msg}` : d[0].msg;
  }
  return 'Submission failed — try again.';
}

// Buildings merged from Google Places carry generated codes (GPL…) that mean
// nothing to people, so only show real campus building codes.
const showCode = (abbr) => !abbr.startsWith('GPL');

function emptyForm() {
  return { name: '', foodType: '', room: '', startsAt: toLocalInput(new Date()), expiresAt: '', notes: '' };
}

export default function SubmitModal({ open, openContext, onClose, onSubmitted }) {
  // openContext: null when opened from header (no preset location), or
  // { lat, lng, buildingAbbr, outsideBuilding, hint } when dragged from FAB.
  const [form, setForm] = useState(emptyForm);
  const [building, setBuilding] = useState(null); // { abbr, full_name } | null
  const [buildingQuery, setBuildingQuery] = useState('');
  const [buildingResults, setBuildingResults] = useState([]);
  const [pin, setPin] = useState(null); // { lat, lng, outside, label } | null
  const [missing, setMissing] = useState({});
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const nameRef = useRef(null);

  // Reset state when opened
  useEffect(() => {
    if (!open) return;
    setForm(emptyForm());
    setBuilding(null); setBuildingQuery(''); setBuildingResults([]);
    setMissing({}); setError(''); setBusy(false);

    if (openContext) {
      setPin({
        lat: openContext.lat, lng: openContext.lng,
        outside: !!openContext.outsideBuilding,
        label: openContext.hint || 'Pinned location on map',
      });
      if (openContext.buildingAbbr) {
        // Show the pinned building's full name in the picker.
        const abbr = openContext.buildingAbbr;
        setBuilding({ abbr, full_name: abbr });
        fetch(`${API_BASE}/buildings?q=${encodeURIComponent(abbr)}`)
          .then(r => r.ok ? r.json() : [])
          .then(list => {
            const hit = list.find(b => b.abbr === abbr);
            if (hit) setBuilding(cur => (cur?.abbr === abbr ? { abbr, full_name: hit.full_name } : cur));
          })
          .catch(() => {});
      }
    } else {
      // No preset — reuse a recent geolocation fix if we have one (from window.__ffp).
      const fix = (typeof window !== 'undefined' ? window.__ffp?.userPos : null);
      setPin(fix ? { lat: fix.lat, lng: fix.lng, outside: false, label: 'Your current location' } : null);
    }
    setTimeout(() => nameRef.current?.focus(), 200);
  }, [open, openContext]);

  // Esc to close — but not mid-submit, and not once something has been typed,
  // since Esc is also how people dismiss the food suggestion list.
  const dirty = !!(form.name || form.foodType || form.room || form.expiresAt || form.notes || buildingQuery);
  useEffect(() => {
    if (!open) return;
    const onKey = (e) => { if (e.key === 'Escape' && !busy && !dirty) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, busy, dirty, onClose]);

  // Building search: plain substring match on abbreviation, name, and aliases.
  useEffect(() => {
    const q = buildingQuery.trim();
    if (building || q.length < 2) { setBuildingResults([]); return; }
    const ctrl = new AbortController();
    const t = setTimeout(() => {
      fetch(`${API_BASE}/buildings?q=${encodeURIComponent(q)}`, { signal: ctrl.signal })
        .then(r => r.ok ? r.json() : [])
        .then(list => setBuildingResults(list.slice(0, 8).map(b => ({ abbr: b.abbr, full_name: b.full_name }))))
        .catch(() => {});
    }, 200);
    return () => { clearTimeout(t); ctrl.abort(); };
  }, [buildingQuery, building]);

  const setField = (key) => (e) => {
    const value = e.target.value;
    setForm(f => ({ ...f, [key]: value }));
    if (missing[key]) setMissing(m => ({ ...m, [key]: false }));
  };

  const pickBuilding = (b) => {
    setBuilding(b);
    setBuildingQuery('');
    setBuildingResults([]);
    setMissing(m => ({ ...m, location: false }));
  };

  const submit = async (e) => {
    e?.preventDefault();
    if (busy) return;

    const m = {
      name: !form.name.trim(),
      foodType: !form.foodType.trim(),
      location: !building && !pin,
    };
    setMissing(m);
    if (m.name || m.foodType || m.location) {
      setError(m.location && !m.name && !m.foodType
        ? 'Pick a building, or drag the Spot-It button onto the map.'
        : 'Fill in the highlighted fields.');
      return;
    }
    if (form.expiresAt && form.startsAt && new Date(form.expiresAt) <= new Date(form.startsAt)) {
      setError('End time must be after the start time.');
      return;
    }

    setBusy(true);
    setError('');

    const payload = {
      name: form.name.trim(),
      food_type: form.foodType.trim(),
      room: form.room.trim() || null,
      description: form.notes.trim() || null,
      starts_at: localInputToIso(form.startsAt),
      expires_at: localInputToIso(form.expiresAt),
    };
    if (building) payload.building_abbr = building.abbr;
    if (pin) {
      payload.lat = pin.lat; payload.lng = pin.lng;
      // "Outside" only applies to the building the pin was dropped next to.
      payload.outside_building = pin.outside && building?.abbr === openContext?.buildingAbbr;
    }

    try {
      const r = await fetch(`${API_BASE}/events/submit`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        setError(r.status === 429 ? 'Too many reports — wait a minute and try again.' : errorMessage(data));
        setBusy(false);
        return;
      }
      onSubmitted?.({ lat: data.lat, lng: data.lng, foodType: data.foodType });
      onClose();
    } catch (err) {
      console.error('[submitSpot]', err);
      setError('Network error — please try again.');
      setBusy(false);
    }
  };

  if (!open) return null;

  const fieldCls = (key) => `spot-input${missing[key] ? ' spot-missing' : ''}`;

  return (
    <div
      id="spot-overlay"
      className="show"
      onClick={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <form id="spot-modal" onSubmit={submit} noValidate>
        <h2>
          <span className="p-logo-icon" style={{ width: '1.1em', height: '1.1em', verticalAlign: -2 }} />
          {' '}Food Spotted!
        </h2>
        <div className="spot-hint">Tell us what, where, and when. Fields marked * are required.</div>

        <label className="spot-field">
          <span>Event name *</span>
          <input
            ref={nameRef} className={fieldCls('name')} value={form.name} onChange={setField('name')}
            maxLength={120} placeholder="e.g. ACM pizza night" disabled={busy} />
        </label>

        <label className="spot-field">
          <span>Food *</span>
          <input
            className={fieldCls('foodType')} value={form.foodType} onChange={setField('foodType')}
            maxLength={80} placeholder="e.g. Pizza" list="spot-food-options" disabled={busy} />
          <datalist id="spot-food-options">
            {FOOD_SUGGESTIONS.map(f => <option key={f} value={f} />)}
          </datalist>
        </label>

        <div className="spot-field">
          <span>Building *</span>
          {building ? (
            <div className="spot-picked">
              <span>🏛 {building.full_name}{building.full_name !== building.abbr && showCode(building.abbr) ? ` (${building.abbr})` : ''}</span>
              <button type="button" className="spot-link" onClick={() => setBuilding(null)} disabled={busy}>Change</button>
            </div>
          ) : (
            <>
              <input
                className={fieldCls('location')} value={buildingQuery}
                onChange={(e) => setBuildingQuery(e.target.value)}
                aria-label="Building" placeholder="Search by name or code, e.g. WALC" autoComplete="off" disabled={busy} />
              {buildingResults.length > 0 && (
                <div className="spot-results">
                  {buildingResults.map(b => (
                    <button key={b.abbr} type="button" className="loc-pick-btn" onClick={() => pickBuilding(b)}>
                      🏛 {b.full_name} {showCode(b.abbr) && <span className="loc-pick-score">{b.abbr}</span>}
                    </button>
                  ))}
                </div>
              )}
              {pin && <div id="spot-loc-hint">📍 No building picked — we'll use the pin: {pin.label}</div>}
            </>
          )}
        </div>

        <label className="spot-field">
          <span>Room or spot</span>
          <input
            className="spot-input" value={form.room} onChange={setField('room')}
            maxLength={60} placeholder="e.g. 1055, or lobby" disabled={busy} />
        </label>

        <div className="spot-row">
          <label className="spot-field">
            <span>Starts</span>
            <input
              type="datetime-local" className="spot-input" value={form.startsAt}
              onChange={setField('startsAt')} disabled={busy} />
          </label>
          <label className="spot-field">
            <span>Until</span>
            <input
              type="datetime-local" className="spot-input" value={form.expiresAt}
              onChange={setField('expiresAt')} disabled={busy} />
          </label>
        </div>
        <div className="spot-note">Leave “Until” empty if you're not sure — the post stays up for {DEFAULT_EVENT_HOURS} hours.</div>

        <label className="spot-field">
          <span>Notes</span>
          <textarea
            id="spot-text" value={form.notes} onChange={setField('notes')}
            maxLength={1000} placeholder="Anything else? e.g. vegetarian options, bring your own plate" disabled={busy} />
        </label>

        <div id="spot-suggestion" role="alert">{error}</div>

        <div className="spot-actions">
          <button id="spot-cancel" type="button" onClick={onClose} disabled={busy}>Cancel</button>
          <button id="spot-submit" type="submit" disabled={busy}>{busy ? 'Submitting…' : 'Submit'}</button>
        </div>
      </form>
    </div>
  );
}
