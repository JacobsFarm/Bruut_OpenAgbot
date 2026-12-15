<script>
    // Aandrijflog: wat er naar de VESC's gestuurd wordt en wat ze terugmelden, elke tik van de
    // regellus (50 Hz). Live te volgen, op te nemen naar data/logs/aandrijving_*.csv, en de laatste
    // minuut kan achteraf nog bewaard worden als er net iets misging.
    import { onMount, onDestroy } from 'svelte';
    import { motors, postJson, fmt } from '../lib/telemetry.js';

    const POLL_MS = 1000;
    const GRAFIEK_S = 10;

    let data = null;
    let fout = null;
    let bezig = false;
    let pauze = false;
    let melding = '';
    let timer = null;

    async function haal() {
        if (pauze) return;
        try {
            // 25 regels per seconde voor de grafiek; in de csv staat alles (50 per seconde).
            const res = await fetch(`/api/aandrijflog?regels=${GRAFIEK_S * 25}&stap=2`);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            data = await res.json();
            fout = null;
        } catch (e) {
            fout = `Geen verbinding met de robot (${e.message})`;
        }
    }

    async function actie(pad, tekst) {
        bezig = true;
        try {
            const antwoord = await postJson(pad);
            melding = antwoord.naam ? `${tekst}: ${antwoord.naam}` : (antwoord.detail ?? tekst);
        } catch (e) {
            melding = 'Mislukt: geen verbinding';
        }
        bezig = false;
        await haal();
    }

    async function verwijder(naam) {
        if (!confirm(`${naam} verwijderen?`)) return;
        try {
            const res = await fetch(`/api/aandrijflog/bestand/${encodeURIComponent(naam)}`, { method: 'DELETE' });
            melding = res.ok ? `${naam} verwijderd` : (await res.json()).detail;
        } catch (e) {
            melding = 'Mislukt: geen verbinding';
        }
        await haal();
    }

    onMount(() => {
        haal();
        timer = setInterval(haal, POLL_MS);
    });
    onDestroy(() => clearInterval(timer));

    // Kolommen op naam, zodat de volgorde in de backend mag veranderen.
    $: k = Object.fromEntries((data?.kolommen ?? []).map((naam, i) => [naam, i]));
    $: regels = data?.regels ?? [];                  // nieuwste eerst
    $: tabel = regels.filter((_, i) => i % 5 === 0).slice(0, 25);
    const w = (rij, naam) => (k[naam] === undefined ? '' : rij[k[naam]]);
    const getal = (rij, naam) => { const v = parseFloat(w(rij, naam)); return isNaN(v) ? null : v; };

    // Grafiek: verstuurd (gestippeld) en gemeten (doorgetrokken) eRPM per wiel.
    const B = 600, H = 170, M = 6;
    $: punten = regels.slice().reverse();
    $: schaal = Math.max(500, ...punten.flatMap((r) =>
        ['ERPM_Verstuurd_L', 'ERPM_Verstuurd_R', 'ERPM_Gemeten_L', 'ERPM_Gemeten_R'].map((n) => Math.abs(getal(r, n) ?? 0))));
    // Onder min_erpm (config) draait een wiel niet: rode stippellijn.
    $: minErpm = $motors.data?.limits?.min_erpm ?? null;
    function lijn(rijen, naam, s) {
        if (rijen.length < 2) return '';
        return rijen.map((r, i) => {
            const x = (i / (rijen.length - 1)) * B;
            const y = H / 2 - ((getal(r, naam) ?? 0) / s) * (H / 2 - M);
            return `${i ? 'L' : 'M'}${x.toFixed(1)},${y.toFixed(1)}`;
        }).join('');
    }
    // Hier uitrekenen (niet in de template), zodat Svelte ze bij elke nieuwe meting opnieuw tekent.
    $: paden = Object.fromEntries(['ERPM_Verstuurd_L', 'ERPM_Verstuurd_R', 'ERPM_Gemeten_L', 'ERPM_Gemeten_R']
        .map((n) => [n, lijn(punten, n, schaal)]));
    $: yVan = (erpm) => H / 2 - (erpm / schaal) * (H / 2 - M);

    $: opname = data?.opname;
    $: laatste = regels[0];
</script>

<div class="log">
    {#if fout}
        <div class="melding rood">{fout}</div>
    {/if}

    <section class="paneel">
        <h3>Opnemen</h3>
        {#if opname}
            <p class="opname"><span class="stip"></span><b>Neemt op</b> {fmt(opname.duur_s, 0)} s, {opname.regels} regels</p>
            <p class="klein">{opname.naam}</p>
            <button class="primair breed" disabled={bezig} on:click={() => actie('/api/aandrijflog/stop', 'Opgeslagen')}>
                Stop opname
            </button>
        {:else}
            <p class="klein">Alles wat de regellus doet, 50 regels per seconde, naar <code>data/logs</code>.
                Stopt vanzelf na een uur.</p>
            <button class="primair breed" disabled={bezig} on:click={() => actie('/api/aandrijflog/start', 'Opname gestart')}>
                Start opname
            </button>
        {/if}
        <button class="breed" disabled={bezig} on:click={() => actie('/api/aandrijflog/bewaar', 'Opgeslagen')}>
            Laatste minuut opslaan
        </button>
        <p class="klein">Ging er net iets mis zonder opname? De laatste {fmt(data?.buffer_s ?? 0, 0)} s staan nog in het
            geheugen.</p>
        {#if melding}<p class="klein let-op">{melding}</p>{/if}
    </section>

    <section class="paneel">
        <div class="kop">
            <h3>eRPM, laatste {GRAFIEK_S} s</h3>
            <button class="klein-knop" on:click={() => (pauze = !pauze)}>{pauze ? 'Verder' : 'Pauze'}</button>
        </div>
        <svg viewBox="0 0 {B} {H}" preserveAspectRatio="none" class="grafiek" aria-label="Verstuurde en gemeten eRPM per wiel">
            <line x1="0" x2={B} y1={H / 2} y2={H / 2} class="nul" />
            {#if minErpm && minErpm < schaal}
                <line x1="0" x2={B} y1={yVan(minErpm)} y2={yVan(minErpm)} class="grens" />
                <line x1="0" x2={B} y1={yVan(-minErpm)} y2={yVan(-minErpm)} class="grens" />
            {/if}
            <path d={paden.ERPM_Verstuurd_L} class="l gestuurd" />
            <path d={paden.ERPM_Verstuurd_R} class="r gestuurd" />
            <path d={paden.ERPM_Gemeten_L} class="l" />
            <path d={paden.ERPM_Gemeten_R} class="r" />
        </svg>
        <div class="legenda klein">
            <span><i class="l"></i>links</span><span><i class="r"></i>rechts</span>
            <span><i class="gestippeld"></i>gestuurd</span><span><i class="vol"></i>gemeten</span>
            <span>schaal ±{fmt(schaal, 0)}</span>
            {#if minErpm}<span><i class="grens"></i>min_erpm {fmt(minErpm, 0)}</span>{/if}
        </div>
        {#if laatste}
            <div class="nu">
                <div><span>Gestuurd L / R</span><b class="num">{w(laatste, 'ERPM_Verstuurd_L')} / {w(laatste, 'ERPM_Verstuurd_R')}</b></div>
                <div><span>Gemeten L / R</span><b class="num">{w(laatste, 'ERPM_Gemeten_L')} / {w(laatste, 'ERPM_Gemeten_R')}</b></div>
                <div><span>Stroom L / R</span><b class="num">{fmt(getal(laatste, 'Motorstroom_L_A'), 1)} / {fmt(getal(laatste, 'Motorstroom_R_A'), 1)} A</b></div>
                <div><span>Accu</span><b class="num">{fmt(getal(laatste, 'Accu_V'), 1)} V</b></div>
            </div>
            {#if w(laatste, 'Aandrijffout')}
                <p class="melding rood">{w(laatste, 'Aandrijffout')}</p>
            {/if}
        {/if}
    </section>

    <section class="paneel">
        <h3>Gebeurtenissen</h3>
        {#if data?.gebeurtenissen?.length}
            <ul class="gebeurtenissen">
                {#each data.gebeurtenissen.slice(0, 40) as g}
                    <li><span class="num">{g.tijd}</span> {g.tekst}</li>
                {/each}
            </ul>
        {:else}
            <p class="klein">Nog niets. Hier komen weigeringen, de dodemansknop, fouten, herstarts van een VESC en
                een wiel dat niet loskomt.</p>
        {/if}
    </section>

    <section class="paneel">
        <h3>Live, elke 0,2 s een regel</h3>
        <div class="tabel">
            <table>
                <thead>
                    <tr>
                        <th>Tijd</th><th>Bron</th><th>Doel</th><th>Ramp</th>
                        <th>Gestuurd L</th><th>R</th><th>Gemeten L</th><th>R</th>
                        <th>A L</th><th>R</th><th>Duty L</th><th>R</th><th>Stuur°</th><th>Gebeurtenis / fout</th>
                    </tr>
                </thead>
                <tbody>
                    {#each tabel as rij}
                        <tr class:fout={w(rij, 'Aandrijffout')}>
                            <td>{w(rij, 'Tijd')}</td>
                            <td>{w(rij, 'Bron')}</td>
                            <td>{fmt(getal(rij, 'Doel_kmh'), 1)}</td>
                            <td>{fmt(getal(rij, 'Gerampt_kmh'), 2)}</td>
                            <td>{w(rij, 'ERPM_Verstuurd_L')}</td><td>{w(rij, 'ERPM_Verstuurd_R')}</td>
                            <td>{w(rij, 'ERPM_Gemeten_L')}</td><td>{w(rij, 'ERPM_Gemeten_R')}</td>
                            <td>{fmt(getal(rij, 'Motorstroom_L_A'), 1)}</td><td>{fmt(getal(rij, 'Motorstroom_R_A'), 1)}</td>
                            <td>{fmt(getal(rij, 'Duty_L'), 2)}</td><td>{fmt(getal(rij, 'Duty_R'), 2)}</td>
                            <td>{fmt(getal(rij, 'Doel_hoek_deg'), 1)}</td>
                            <td class="tekst">{w(rij, 'Gebeurtenis') || w(rij, 'Aandrijffout') || w(rij, 'Geofence')}</td>
                        </tr>
                    {/each}
                </tbody>
            </table>
        </div>
    </section>

    <section class="paneel">
        <h3>Bestanden in data/logs</h3>
        {#if data?.bestanden?.length}
            <ul class="bestanden">
                {#each data.bestanden as b}
                    <li>
                        <a href={`/api/aandrijflog/bestand/${encodeURIComponent(b.naam)}`} download={b.naam}>{b.naam}</a>
                        <span class="klein">{b.tijd} · {fmt(b.kb, 0)} kB</span>
                        {#if b.naam !== opname?.naam}
                            <button class="klein-knop" on:click={() => verwijder(b.naam)} aria-label={`${b.naam} verwijderen`}>×</button>
                        {/if}
                    </li>
                {/each}
            </ul>
        {:else}
            <p class="klein">Nog geen opnames.</p>
        {/if}
    </section>
</div>

<style>
    .log { display: flex; flex-direction: column; gap: 12px; }
    .breed { width: 100%; margin-top: 8px; padding: 12px; font-weight: 650; }
    .opname { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin: 0; }
    .stip { width: 10px; height: 10px; border-radius: 50%; background: var(--rood); animation: knipper 1s infinite; }
    @keyframes knipper { 50% { opacity: 0.25; } }
    .let-op { margin-top: 8px; color: var(--inkt); }

    .kop { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
    .kop h3 { margin: 0; }
    .klein-knop { padding: 4px 10px; min-height: 0; font-size: 13px; }

    .grafiek { width: 100%; height: 170px; display: block; background: var(--vlak2); border-radius: 8px; }
    .grafiek path { fill: none; stroke-width: 2; vector-effect: non-scaling-stroke; }
    .grafiek path.gestuurd { stroke-dasharray: 6 4; stroke-width: 1.5; }
    .grafiek .l { stroke: var(--accent); }
    .grafiek .r { stroke: #e08a00; }
    .grafiek .nul { stroke: var(--inkt2); stroke-width: 1; vector-effect: non-scaling-stroke; }
    .grafiek .grens { stroke: var(--rood); stroke-width: 1; stroke-dasharray: 2 4; vector-effect: non-scaling-stroke; }
    .legenda { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 6px; }
    .legenda i { display: inline-block; width: 18px; height: 0; vertical-align: middle; margin-right: 4px; border-top: 3px solid var(--inkt2); }
    .legenda i.l { border-color: var(--accent); }
    .legenda i.r { border-color: #e08a00; }
    .legenda i.gestippeld { border-top-style: dashed; }
    .legenda i.grens { border-top: 2px dotted var(--rood); }

    .nu { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; margin-top: 10px; }
    .nu div { display: flex; flex-direction: column; }
    .nu span { font-size: 12px; color: var(--inkt2); text-transform: uppercase; letter-spacing: 0.05em; }
    .nu b { font-size: 17px; }

    .gebeurtenissen, .bestanden { list-style: none; margin: 0; padding: 0; max-height: 280px; overflow-y: auto; }
    .gebeurtenissen li { padding: 5px 0; border-top: 1px solid var(--lijn); font-size: 14px; }
    .gebeurtenissen li:first-child { border-top: none; }
    .gebeurtenissen .num { color: var(--inkt2); margin-right: 6px; }
    .bestanden li { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 6px 0; border-top: 1px solid var(--lijn); }
    .bestanden li:first-child { border-top: none; }
    .bestanden a { font-weight: 600; word-break: break-all; flex: 1 1 auto; }
    .bestanden .klein-knop { margin-left: auto; }

    .tabel { overflow-x: auto; }
    table { border-collapse: collapse; font-size: 12.5px; font-variant-numeric: tabular-nums; white-space: nowrap; }
    th, td { padding: 3px 6px; text-align: right; border-bottom: 1px solid var(--lijn); }
    th { color: var(--inkt2); font-weight: 600; position: sticky; top: 0; background: var(--vlak); }
    td:first-child, td:nth-child(2), th:first-child, th:nth-child(2), .tekst { text-align: left; }
    tr.fout td { color: var(--rood); }

    @media (min-width: 720px) { .nu { grid-template-columns: repeat(4, 1fr); } }
</style>
