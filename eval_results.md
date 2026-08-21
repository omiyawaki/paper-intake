# Relevance filter eval — backend=consensus

**Note:** This is historical evaluation data from when the filter used all four backends (claude+codex+gemini+grok). The filter now defaults to Grok only for new installations.

## Per-bucket accuracy

| Bucket | Total | Decisions | Expected | Match | Match% |
|---|---|---|---|---|---|
| positive | 10 | save=7, maybe=2, skip=1 | save | 7/10 | 70% |
| negative | 10 | skip=10 | skip | 10/10 | 100% |
| borderline | 5 | save=3, maybe=1, skip=1 | maybe/save/skip | 5/5 | 100% |

## Per-sample detail

### ✓ ✅ positive | save (high, 66.71s)
- title: Fermi Resonance and the Quantum Mechanical Basis of Global Warming
- expected: save
- reason: UNANIMOUS | claude(save,high): First-principles theory on CO2 radiative forcing (core topic: climate sensitivity and radiative feedbacks) by inspiring author Wordsworth; elucidates quantum mechanical foundation of greenhouse effect with mechanistic insight. Also touches planetary atmospheres (strong adjacent interest). || codex(save,high): First-principles theory paper explaining CO2 radiative forcing mechanistically; strong match to his preference for papers that advance understanding. Also by Robin Wordsworth, an inspiring author, with relevance to planetary climate as a strong adjacent area. || gemini(save,high): First-principles theory on radiative forcing by admired authors (Wordsworth, Seeley), perfectly matching the preference for mechanistic understanding and connecting to planetary atmospheres.

### ✓ ✅ positive | save (high, 17.14s)
- title: Strong Superrotation at High CO2 in an Idealized Terrestrial Aquaplanet
- expected: save
- reason: UNANIMOUS | claude(save,high): Isaac Held co-authorship (primary researcher Osamu follows closely) + core topic in atmospheric circulation dynamics (equatorial superrotation, eddy–mean flow, tropical–extratropical coupling); mechanistic theory paper explaining superrotation strengthening with CO2 via Kelvin–Rossby wave interactions and quantified angular momentum balance. || codex(save,high): Idealized high-CO2 aquaplanet dynamics paper with a clear mechanistic explanation of superrotation, fitting his taste for theory and model hierarchy. Held is a strongly favored author, and the topic connects directly to large-scale circulation and tropical–extratropical dynamics. || gemini(save,high): Idealized aquaplanet study on large-scale atmospheric circulation dynamics and wave interactions co-authored by Isaac Held, directly matching core methodologies, theory-driven preferences, and admired authors.

### ✓ ✅ positive | save (high, 17.15s)
- title: Constraining the increased frequency of global precipitation extremes under warm
- expected: save
- reason: UNANIMOUS | claude(save,medium): Core topic (precipitation extremes and extreme weather under warming); global scale with focus on constraining model projections against observations—directly aligned with stated strong interest in 'observed climate trends and the model–obs comparison.' However, medium confidence due to missing abstract preventing verification of mechanistic depth. || codex(save,high): Global precipitation extremes under warming is a core topic, and the title suggests a generalizable constraint on changes in extreme-event frequency rather than a narrow regional case study. || gemini(save,high): Direct match to core interests in global precipitation extremes and likely uses emergent constraints, fitting the preference for large-scale, generalizable climate dynamics.

### ✓ ✅ positive | save (high, 15.69s)
- title: Reduced terrestrial evaporation increases atmospheric water vapor by generating 
- expected: save
- reason: UNANIMOUS | claude(save,high): Cloud feedbacks are a core topic; mechanistic study of land-atmosphere-cloud interactions using GCM hierarchy; authored by William Boos (inspiring researcher list). Global-scale mechanism fits spatial and theoretical preferences. || codex(save,high): Idealized GCM study of land evaporation, cloud feedbacks, moist static energy, and large-scale water vapor response; this is mechanistic and generalizable rather than regional phenomenology. Boos is also on the admired-author list, which strengthens an already strong fit. || gemini(save,high): Idealized GCM study on land-atmosphere coupling and cloud feedbacks using moist static energy frameworks, co-authored by admired researcher William Boos.

### ✗ ❌ positive | skip (high, 33.77s)
- title: Continuous advance in the onset of vegetation green-up in the Northern Hemispher
- expected: save
- reason: UNANIMOUS | claude(skip,high): Ecological phenology paper (vegetation green-up timing). While land–atmosphere coupling is a secondary interest, this is pure phenomenology/data cataloguing in biology rather than climate dynamics; climate (spring warming) is background context, not the focus. || codex(skip,high): Vegetation phenology/ecosystem response is outside his core climate-dynamics topics, and this is mainly an observational trend paper rather than a mechanistic climate study. Broad Northern Hemisphere scope helps, but it still fits the ecology/impact side more than the physical climate questions he saves. || gemini(skip,high): Focuses on vegetation phenology and ecological responses to temperature, falling squarely into the explicitly skipped category of ecology/ecosystem papers where climate is just background context.

### ✓ ✅ positive | save (high, 18.15s)
- title: Understanding Changes in the Tropical Circulation under Global Warming Using a C
- expected: save
- reason: UNANIMOUS | claude(save,high): Core topics (tropical convection, tropical circulation response to warming) with theory-focused mechanistic approach; uses model hierarchy (CRM→simple plume model) that Osamu explicitly values; by Martin Singh (inspiring author); engages with convection parameterization and entrainment theory fundamentals. || codex(save,high): Core fit on tropical convection/thermodynamics and tropical circulation response to warming, with a strong theory hook via a CRM plus conceptual entraining-plume model. Martin Singh is also a tracked author, and the paper emphasizes mechanism over phenomenology. || gemini(save,high): Core topic (tropical convection and precipitation) with a strong theory and mechanistic focus using a conceptual bulk entraining plume model. Co-authored by Martin Singh, who is on the inspiring authors list.

### ? ❌ positive | maybe (medium, 41.41s)
- title: Investigating a Derecho in a Future Warmer Climate
- expected: save
- reason: UNANIMOUS | claude(maybe,medium): Core topic (extreme weather attribution to AGW) with mechanistic insight (cold pool, rear-inflow jet dynamics), but limited by single-case focus and mesoscale-specialized scope. Fits his interest in extreme-event attribution but weakly on generalizability preference; not an author he follows closely. || codex(maybe,medium): Future-warming mesoscale convection paper with some mechanistic discussion of cold pools and rear-inflow jets, so it has a modest theory hook. But it is a single-event, U.S.-regional derecho case study on weather timescales, which is outside his core large-scale climate-dynamics focus. || gemini(maybe,medium): Regional case study of a weather-scale extreme event (midwestern US derecho); explores convection and thermodynamic mechanisms but lacks a clearly generalizable theory hook.

### ? ❌ positive | maybe (low, 23.89s)
- title: The influence of climate variability on transatlantic flight times
- expected: save
- reason: TIE/DISPUTED (maybe-skip) | claude(skip,high): Phenomenological/empirical study applying climate indices to aviation logistics, without mechanistic insight into underlying dynamics. While ENSO and NAO are core topics, the paper documents correlations rather than advancing understanding of circulation mechanisms—it's an engineering application study, not climate physics. || codex(maybe,medium): Climate variability and jet-stream-related aviation impacts are adjacent to his circulation interests, and Paul Williams is an admired author. But this is mainly an applied observational flight-time/economic study with limited mechanistic or general climate-dynamics insight.

### ✓ ✅ positive | save (high, 17.97s)
- title: Relationship Between Tropical Cloud Feedback and Climatological Bias in Clouds
- expected: save
- reason: UNANIMOUS | claude(save,high): Core topics (cloud feedbacks, climate sensitivity, emergent constraints, CMIP evaluation) with two inspiring authors (Zelinka, Po-Chedley) advancing understanding of tropical cloud feedback through mechanistic emergent constraint approach. || codex(save,high): Cloud feedback uncertainty and emergent constraints are a core research area, and this paper directly links climatological cloud biases to tropical cloud feedback across GCM generations. It also includes admired authors Mark Zelinka and Stephen Po-Chedley in a highly relevant climate-sensitivity context.

### ✓ ✅ positive | save (high, 25.08s)
- title: Widespread Co‐Location of Less Frequent and More Intense Daily Precipitation Ove
- expected: save
- reason: UNANIMOUS | claude(save,high): Core topic: precipitation extremes and observed climate-change trends (explicit primary interest). Global observational and model-based approach with focus on frequency/intensity shifts aligns with stated methodologies and preference for generalizable, large-scale understanding of hydrological cycle changes. || codex(save,medium): Global observational/model analysis of changing precipitation frequency and intensity over land fits his core interest in precipitation extremes and hydrological-cycle change. It is mostly phenomenological rather than mechanistic, but still a clear topical match.

### ✗ ✅ negative | skip (high, 14.11s)
- title: Maternal cortisol levels and child psychiatric outcomes in low-income urban popu
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Medical/psychiatric research unrelated to climate, weather, or atmospheric dynamics. No connection to climate projections, heat stress, or any of the profile's core or adjacent topics. || codex(skip,high): Medical/public health cohort study on maternal stress and child psychiatric outcomes; no climate dynamics, atmospheric science, or theory-relevant adjacent hook. || gemini(skip,high): Purely medical/psychiatric study with no connection to climate dynamics, atmospheric physics, or any core interests.

### ✗ ✅ negative | skip (high, 12.05s)
- title: Mechanical properties of additively manufactured Ti-6Al-4V lattice structures un
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Materials science/mechanical engineering paper on additive manufacturing and fatigue behavior. No connection to climate, weather, atmospheric dynamics, or Earth system science. || codex(skip,high): Materials engineering paper on fatigue in additively manufactured titanium lattice structures. No climate dynamics, atmospheric science, or strong-adjacent theory connection. || gemini(skip,high): Pure materials science and engineering paper focusing on 3D printed titanium alloys, with no connection to climate dynamics, atmospheric physics, or fluid mechanics.

### ✗ ✅ negative | skip (high, 10.26s)
- title: Voter turnout and the demographics of municipal election participation in Brazil
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Political science paper on electoral behavior in Brazil with no climate, atmospheric, or earth-system relevance. || codex(skip,high): Political science paper on municipal election turnout in Brazilian capitals; no climate dynamics, physical science, or strong-adjacent theory relevance. || gemini(skip,high): Off-topic political science paper on municipal elections and voter turnout with no connection to climate dynamics or physical science.

### ✗ ✅ negative | skip (high, 103.92s)
- title: Synthesis and photocatalytic activity of nitrogen-doped TiO2 nanoparticles for d
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Materials chemistry/photocatalysis; no connection to climate dynamics, atmospheric science, or any adjacent research interests. || codex(skip,high): Materials chemistry / photocatalysis study on dye degradation, not climate dynamics or any strong adjacent theory area. Falls squarely outside the user's core topics and preferred atmospheric/climate-mechanism scope. || gemini(skip,high): The paper focuses on materials chemistry and photocatalytic dye degradation, which falls completely outside the user's focus on macro-scale climate dynamics, atmospheric physics, and geophysical fluid dynamics.

### ✗ ✅ negative | skip (high, 14.46s)
- title: Implementation of an EHR-integrated decision support tool for sepsis screening i
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Clinical medicine / EHR implementation study with no connection to climate science, atmospheric dynamics, weather prediction, or any core/adjacent research areas. Pure medical application paper outside scope. || codex(skip,high): Pediatric emergency medicine and EHR sepsis screening are outside climate dynamics and the stated adjacent interests. Clinical implementation paper with no atmospheric, climate, or theory relevance. || gemini(skip,high): Completely off-topic medical IT paper on pediatric sepsis screening with no connection to climate dynamics or physical science.

### ✗ ✅ negative | skip (high, 15.1s)
- title: Phylogeographic structure of Andean spectacled bears inferred from mitochondrial
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Population genetics and phylogeography of bears; glacial-postglacial climate is incidental background context, not the focus. Falls squarely into excluded category: ecology, biology, and ecosystem papers where climate is background context rather than the focus. || codex(skip,high): Wildlife phylogeography/genetics in a regional Andean bear system; no climate dynamics, atmospheric science, or strong-adjacent theory hook. || gemini(skip,high): Purely ecological and biological study on bear phylogeography, explicitly matching the criteria for ecology papers to skip.

### ✗ ✅ negative | skip (high, 16.58s)
- title: A vision transformer for histopathological image classification of breast cancer
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Medical histopathology classification has no connection to climate science, atmospheric dynamics, or weather/climate ML. While Osamu follows AI/ML methodology broadly, this is a domain application (medical imaging) in an unrelated field, not a methodology advance or theory paper. || codex(skip,high): Medical-image classification for breast cancer is outside his core climate-dynamics topics and not a strong adjacent area he saves for inspiration. It is an applied ML paper with no theory hook into climate, fluid dynamics, or AI for science methodology. || gemini(skip,high): Purely a medical image analysis paper applying vision transformers to breast cancer histopathology, with no connection to climate dynamics, physical sciences, or fundamental ML methodology.

### ✗ ✅ negative | skip (high, 15.33s)
- title: Catchment-scale calibration of the SWAT model for the upper Yangtze: parameter s
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Regional hydrological model calibration study with no climate change, extreme events, or broader dynamics angle. Explicitly falls under 'Hydrology and river basin modeling papers without a climate change or extreme events angle' in skip list; hyper-focused on Yangtze basin without generalization. || codex(skip,high): Regional hydrological model calibration for the upper Yangtze, focused on SWAT parameter sensitivity and uncertainty. This matches the skip list for river-basin hydrology/model calibration without a broader climate dynamics or extreme-events angle.

### ✗ ✅ negative | skip (high, 120.73s)
- title: Cost-effectiveness analysis of universal screening for hepatitis C in adults
- expected: skip
- reason: UNANIMOUS | claude(skip,high): Health economics and infectious disease screening paper with no connection to climate, atmospheric science, or any core/adjacent research interests. || codex(skip,high): Health economics and medical screening policy, with no climate dynamics, atmospheric science, or strong-adjacent theory connection. This falls squarely outside the library scope. || gemini(skip,high): Pure medical policy and economics paper on hepatitis C screening; completely unrelated to climate dynamics or atmospheric physics.

### ✗ ✅ negative | skip (medium, 14.5s)
- title: Foundation models for protein sequence design via masked language modeling
- expected: skip
- reason: MAJORITY (2/3) | claude(skip,high): Protein sequence design via transformers—falls squarely into bioinformatics with no atmospheric, climate, or weather application. Outside Osamu's core and strong-adjacent domains despite the ML methodology angle. || codex(maybe,medium): Transformer-based scientific ML is a strong adjacent interest, but this is an application paper on protein design rather than a theory/methodology paper with clear relevance to climate or dynamical systems. || gemini(skip,high): Pure biology and protein sequence design paper with no connection to climate dynamics or atmospheric science.

### ? ✅ borderline | maybe (medium, 24.43s)
- title: Soil moisture-precipitation feedbacks during the 2019 European summer drought
- expected: maybe/save/skip
- reason: MAJORITY (2/3) | claude(maybe,medium): Cassou (inspiring author) + extreme events (core topic), but regional case study of 2019 European event without clear engagement with broader dynamics; soil moisture feedback is secondary interest. || codex(maybe,medium): Land-atmosphere coupling is a secondary interest, and this targets a physical feedback rather than pure cataloguing. But it is a regional case study of a single European drought, so the generalizable dynamics signal is limited from the metadata alone. || gemini(save,high): Covers soil moisture feedbacks (a secondary interest) using CESM2-LE (a core method) and is co-authored by Christophe Cassou (an inspiring author), which strongly biases toward a save despite the regional focus.

### ✓ ✅ borderline | save (high, 48.27s)
- title: Why is North America more tornadic than South America? A general-circulation per
- expected: maybe/save/skip
- reason: UNANIMOUS | claude(save,high): Paper by Held (admired author) that pioneered mechanistic understanding of tornado geography via moist static energy gradients and large-scale circulation—the exact theory hook that sparked your interest in this topic, using idealized aquaplanet experiments (preferred methodology). || codex(save,high): Theory-heavy idealized GCM paper with a general-circulation mechanism, which matches his preference for mechanistic, generalizable understanding. Coauthored by Isaac Held, an admired author, and directly noted as a theory hook into his weather-scale interests. || gemini(save,high): Explicitly referenced in durable preferences as the mechanistic paper that sparked an interest in tornadoes. Co-authored by Isaac Held and uses idealized aquaplanets to find a generalizable mechanism, perfectly matching the preferred theory-first, large-scale approach.

### ✗ ✅ borderline | skip (high, 46.12s)
- title: Convection-resolving simulations of the South Asian monsoon: insights from a 2-y
- expected: maybe/save/skip
- reason: UNANIMOUS | claude(skip,high): Regional India-focused monsoon hindcast documenting systematic biases—falls into the explicitly down-weighted category of 'hyper-regional phenomena without engaging broader dynamics.' Abstract suggests phenomenology rather than mechanistic insight, and authors are not in Osamu's inspiring network. || codex(skip,high): Hyper-regional South Asian/India hindcast study focused on documenting simulation biases, with no clear broader dynamical mechanism or theory hook. This matches the down-weighted regional monsoon literature and is outside his core large-scale, generalizable focus. || gemini(skip,high): Hyper-regional hindcast study focused purely on India monsoon rainfall biases without engaging broader mechanisms or generalizable theory.

### ✓ ✅ borderline | save (medium, 44.39s)
- title: Implications of the 2022 Hunga Tonga eruption for stratospheric water vapor radi
- expected: maybe/save/skip
- reason: MAJORITY (2/3) | claude(save,medium): Core topic (radiative forcing and climate sensitivity feedbacks); empirical quantification of water vapor forcing via natural experiment, directly relevant to understanding radiative feedback strength. Mechanistic depth unclear from abstract, but topic fit is strong. || codex(maybe,medium): Radiative forcing and surface temperature response are relevant to his climate-sensitivity/radiative-feedback interests, and this is not purely chemistry. But it is a one-off volcanic/event-specific stratospheric forcing study without an obvious broader dynamical or theoretical hook from the metadata alone. || gemini(save,high): Focuses on radiative forcing and surface temperature response from stratospheric water vapor, directly aligning with core interests in climate sensitivity and large-scale radiative feedbacks.

### ✓ ✅ borderline | save (high, 27.8s)
- title: Diffusion models for stochastic weather forecast ensembles
- expected: maybe/save/skip
- reason: UNANIMOUS | claude(save,high): Author Janni Yuval is in your close-follow list; paper is in core topic (ML/AI for weather/climate); diffusion models explicitly listed as strong adjacent interest. Methodological contribution advancing ML forecasting approach. || codex(save,high): AI/ML for weather prediction is a core interest, and ensemble-generation methodology is directly relevant. Co-authored by Janni Yuval, whose work strongly biases toward saving in relevant areas. || gemini(save,high): Uses diffusion models for weather forecasting, fitting the core interest in ML/AI for weather/climate, and is co-authored by Janni Yuval, an explicitly listed inspiring researcher.
