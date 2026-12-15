<script>
    // Handmatig rijden met twee schuiven: bovenaan de snelheid (links van het midden = achteruit,
    // rechts = vooruit), daaronder het stuur (links / rechts). Een schuif blijft staan waar je hem
    // loslaat. Zolang de snelheid niet 0 is gaat er tien keer per seconde een commando naar de
    // robot; valt dat weg (wifi, scherm uit, ander tabblad), dan remt hij zelf af (dodemansknop,
    // manual_timeout_s in de config).
    import { onMount, onDestroy } from 'svelte';
    import { motors, status, postJson, fmt, grensOmlaag, bron, tril, schermAan } from '../lib/telemetry.js';

    const ZEND_MS = 100;

    let snelheid = 0;             // km/h, negatief = achteruit
    let stuur = 0;                // -100 (links) .. 100 (rechts), procent van de maximale middenhoek
    let blokkade = null;          // waarom de robot het laatste commando weigerde
    let verbonden = true;

    // Grenzen uit de VESC-config van de backend.
    $: grenzen = $motors.data?.limits;
    $: maxVooruit = grensOmlaag(grenzen?.max_kmh ?? 4.6);
    $: maxAchteruit = grensOmlaag(grenzen?.max_reverse_kmh ?? 2.3);
    $: minKmh = grenzen?.min_kmh ?? 1.4;
    $: timeoutS = $motors.data?.drive?.manual_timeout_s ?? 1.5;

    // Onder het minimum van de VESC draait een wiel niet; de backend rijdt dan op het minimum.
    // Laat zien wat hij werkelijk gaat doen.
    $: effectief = snelheid === 0 ? 0 : Math.sign(snelheid) * Math.max(Math.abs(snelheid), minKmh);

    // --- Verzenden: één verzoek tegelijk, altijd met de nieuwste stand ---
    let onderweg = false;
    let nogEens = false;
    let hartslag = null;
    let laatstGelukt = performance.now();

    async function zend() {
        if (onderweg) { nogEens = true; return; }
        onderweg = true;
        do {
            nogEens = false;
            const v = snelheid;
            try {
                const antwoord = await postJson('/api/nav/manual_drive',
                    { speed_kmh: v, steering_percentage: stuur, bron });
                verbonden = true;
                laatstGelukt = performance.now();
                const was = blokkade;
                blokkade = antwoord.status === 'blocked' ? antwoord.msg : null;
                if (blokkade) {
                    // De aandrijving weigert. Schuif terug naar 0 en zeg dat ook tegen de robot,
                    // zodat hij na het vrijgeven niet vanzelf weer wegrijdt op de oude stand.
                    if (!was) tril([60, 40, 60]);
                    if (v !== 0 && snelheid === v) { snelheid = 0; nogEens = true; }
                }
            } catch (e) {
                verbonden = false;
            }
        } while (nogEens);
        onderweg = false;
    }

    // Dodemansknop: zolang er gereden wordt herhalen we het commando.
    function tik() {
        // Bij stilstand gaat er niets heen: de klok loopt dan gewoon mee.
        if (snelheid === 0) { laatstGelukt = performance.now(); return; }
        // Zo lang geen antwoord dat de dodemansknop de robot al heeft stilgezet: schuif op 0,
        // anders rijdt hij weer weg zodra de wifi terugkomt. (Een hangend verzoek kan lang
        // duren, daarom hier in de tik en niet pas als het verzoek mislukt.)
        if (performance.now() - laatstGelukt > timeoutS * 1000) {
            snelheid = 0;
            verbonden = false;
            tril([60, 40, 60]);
            zend();
            return;
        }
        zend();
    }

    function snelheidGewijzigd() {
        snelheid = Math.round(snelheid * 10) / 10;
        zend();
    }

    // Voelbaar: nu gaat hij rijden, of nu staat hij.
    let rijdtVorig = false;
    $: if ((snelheid !== 0) !== rijdtVorig) { rijdtVorig = snelheid !== 0; tril(12); }

    function stop() {
        snelheid = 0;
        zend();
    }

    function stuurRecht() {
        stuur = 0;
        zend();
    }

    // Toetsenbord (desktop): spatie of Escape = stoppen. Pijltjes werken op de schuif die
    // de focus heeft.
    function toets(e) {
        if (['SELECT', 'TEXTAREA'].includes(document.activeElement?.tagName)) return;
        if (e.key === ' ' || e.key === 'Escape') { e.preventDefault(); stop(); }
    }

    onMount(() => {
        schermAan(true);
        window.addEventListener('keydown', toets);
        hartslag = setInterval(tik, ZEND_MS);
    });

    onDestroy(() => {
        schermAan(false);
        window.removeEventListener('keydown', toets);
        clearInterval(hartslag);
        // Weg van dit scherm is niet meer aan het stuur.
        if (snelheid !== 0) {
            snelheid = 0;
            postJson('/api/nav/manual_drive', { speed_kmh: 0, steering_percentage: 0, bron }).catch(() => {});
        }
    });

    $: wielen = $motors.data?.wheels;
    $: rijopdracht = $motors.data?.drive;
    $: missieLoopt = $status.data && ($status.data.ab_active || $status.data.missie_actief || $status.data.navigator_active);
    // Het gekleurde deel van de schuif loopt vanaf het midden (0) naar de knop.
    $: nulPct = maxAchteruit + maxVooruit > 0 ? (maxAchteruit / (maxAchteruit + maxVooruit)) * 100 : 50;
    $: knopPct = maxAchteruit + maxVooruit > 0 ? ((snelheid + maxAchteruit) / (maxAchteruit + maxVooruit)) * 100 : 50;
    $: stuurPct = (stuur + 100) / 2;
</script>

<div class="pagina rijden">
    <div class="live paneel">
        <div><span>GPS</span><b class="num">{fmt($status.data?.speed_kmh, 1)}</b><small>km/h</small></div>
        <div><span>Wielen L / R</span><b class="num">{fmt(wielen?.left?.speed_kmh, 1)} / {fmt(wielen?.right?.speed_kmh, 1)}</b><small>km/h</small></div>
        <div><span>Stuur</span><b class="num">{fmt(rijopdracht?.angle_degrees, 0)}°</b><small>midden</small></div>
    </div>

    {#if !verbonden}
        <div class="melding rood">Commando komt niet aan. De robot remt na {timeoutS} s vanzelf af.</div>
    {:else if blokkade}
        <div class="melding rood"><b>Rijden geweigerd:</b> {blokkade}</div>
    {:else if missieLoopt}
        <div class="melding oranje">Er rijdt een missie. Verschuif je een schuif, dan stopt die en neem jij over.</div>
    {/if}

    <div class="paneel schuif" class:rijdt={snelheid !== 0}>
        <div class="kop">
            <h3>Snelheid</h3>
            <div class="waarde">
                <span class="groot-getal">{fmt(Math.abs(snelheid), 1)}<small> km/h</small></span>
                <span class="richting">{snelheid > 0 ? 'vooruit' : snelheid < 0 ? 'achteruit' : 'stil'}</span>
            </div>
        </div>
        {#if effectief !== snelheid}
            <p class="klein let-op">Rijdt {fmt(Math.abs(effectief), 1)} km/h: langzamer kunnen de wielen niet draaien.</p>
        {/if}
        <input type="range" min={-maxAchteruit} max={maxVooruit} step="0.1"
               bind:value={snelheid} on:input={snelheidGewijzigd}
               style="--van: {Math.min(nulPct, knopPct)}%; --tot: {Math.max(nulPct, knopPct)}%; --nul: {nulPct}%"
               aria-label="Snelheid in km/h, links van het midden achteruit, rechts vooruit">
        <div class="schaal">
            <span>achteruit {fmt(maxAchteruit, 1)}</span>
            <span class="nul" style="left: calc({nulPct}% + {(50 - nulPct) * 0.4}px)">0</span>
            <span>vooruit {fmt(maxVooruit, 1)}</span>
        </div>
        <button class="stop" on:click={stop}>Stop</button>
    </div>

    <div class="paneel schuif">
        <div class="kop">
            <h3>Stuur</h3>
            <div class="waarde">
                <span class="groot-getal">{Math.abs(stuur)}<small> %</small></span>
                <span class="richting">{stuur > 0 ? 'rechts' : stuur < 0 ? 'links' : 'rechtuit'}</span>
            </div>
        </div>
        <input type="range" min="-100" max="100" step="1"
               bind:value={stuur} on:input={zend}
               style="--van: {Math.min(50, stuurPct)}%; --tot: {Math.max(50, stuurPct)}%; --nul: 50%"
               aria-label="Stuur in procent, links of rechts">
        <div class="schaal">
            <span>links</span>
            <span>recht</span>
            <span>rechts</span>
        </div>
        <button on:click={stuurRecht}>Stuur recht</button>
    </div>

    <p class="klein uitleg">
        De schuiven blijven staan waar je ze loslaat. Ook als de verbinding wegvalt of het scherm
        uitgaat remt hij binnen {timeoutS} s af. Op een toetsenbord: spatie of Esc = stop.
    </p>
</div>

<style>
    .live { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; padding: 10px 12px; text-align: center; }
    .live div { display: flex; flex-direction: column; line-height: 1.15; min-width: 0; }
    .live span { font-size: 12px; color: var(--inkt2); text-transform: uppercase; letter-spacing: 0.06em; }
    .live b { font-size: 21px; white-space: nowrap; }
    .live small { font-size: 12px; color: var(--inkt2); }

    .schuif .kop { display: flex; align-items: flex-end; justify-content: space-between; gap: 12px; margin-bottom: 6px; }
    .schuif .kop h3 { margin: 0; }
    .waarde { display: flex; align-items: baseline; gap: 10px; }
    .waarde .groot-getal { font-size: 38px; }
    .richting { font-size: 15px; color: var(--inkt2); font-weight: 600; min-width: 5.5em; text-align: right; }
    .schuif.rijdt .richting { color: var(--accent); }
    .let-op { margin: 0 0 4px; }

    /* Groter dan de standaardschuif: dit is het stuur. Het stuk tussen 0 en de knop kleurt mee,
       met een streepje op de nul. */
    .schuif input[type='range'] { height: 56px; }
    .schuif input[type='range']::-webkit-slider-runnable-track {
        height: 12px; border-radius: 6px;
        background:
            linear-gradient(var(--inkt2), var(--inkt2)) var(--nul) 50% / 2px 100% no-repeat,
            linear-gradient(to right, var(--lijn) var(--van), var(--accent) var(--van), var(--accent) var(--tot), var(--lijn) var(--tot));
    }
    .schuif input[type='range']::-moz-range-track {
        height: 12px; border-radius: 6px;
        background:
            linear-gradient(var(--inkt2), var(--inkt2)) var(--nul) 50% / 2px 100% no-repeat,
            linear-gradient(to right, var(--lijn) var(--van), var(--accent) var(--van), var(--accent) var(--tot), var(--lijn) var(--tot));
    }
    .schuif input[type='range']::-webkit-slider-thumb { width: 40px; height: 40px; margin-top: -14px; }
    .schuif input[type='range']::-moz-range-thumb { width: 34px; height: 34px; }

    .schuif { user-select: none; -webkit-user-select: none; }
    .schaal { position: relative; display: flex; justify-content: space-between; font-size: 12.5px; color: var(--inkt2); margin: -4px 0 10px; }
    .schaal .nul { position: absolute; top: 0; transform: translateX(-50%); }
    .schuif button { width: 100%; padding: 12px; font-weight: 650; }
    .schuif button.stop { background: var(--rood, #c62828); border-color: var(--rood, #c62828); color: #fff; }
    .uitleg { text-align: center; }

    @media (orientation: landscape) and (max-height: 540px) {
        .rijden { padding-top: 8px; gap: 8px; }
        .live { display: none; }
        .uitleg { display: none; }
        .waarde .groot-getal { font-size: 30px; }
    }
</style>
