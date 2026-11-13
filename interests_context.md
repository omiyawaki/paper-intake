# User-provided research context

This file is the durable, hand-curated context for the relevance filter. Unlike `interests.md`, which is regenerated from library data, this file captures **philosophical value judgments that hold regardless of what the data shows**. Edit freely; never regenerated automatically.

The relevance filter combines this with `interests.md`:
- `interests.md` answers **what topics** are core (derived from library)
- this file answers **how to evaluate** within those topics (your durable preferences)

A non-theory paper in a core topic is still a save. A theory paper that perfectly matches the philosophical preferences below but is on a topic you don't work in is still a skip. These preferences are tiebreakers and intensifiers, not filters.

## arXiv

An arXiv preprint is part of the literature to consider, especially in machine learning, computer science, and methods. Judge it on the work. Do not skip it because it has no journal version.

Weather and climate server preprints are a different case. EGUsphere, ESS Open Archive, and Research Square are not a substitute for the journal article. A conference abstract from an atmospheric or climate meeting is still a skip.

## Paper type / style I value most

I most admire **theory** and papers that **advance understanding** — not papers that just report raw findings without deep explanation. The bar is conceptual clarity and mechanistic insight, not data novelty. This doesn't mean every paper I save has to be theory — many phenomenology papers in my core topics are still relevant — it means theory papers in core topics should be considered especially strong matches.

When two papers cover the same topic, prefer the one that:

- offers a mechanism, scaling, or first-principles argument over the one that only documents a phenomenon
- builds a model (analytical or simple numerical) that explains *why* something happens
- challenges an existing framework or replaces vague intuition with a sharp argument
- generalizes beyond a specific dataset / region / GCM

Lower priority (still relevant if topic is core, but less so):

- pure phenomenology / cataloguing
- single-model studies that report results without explaining mechanism
- intercomparison-only papers without a unifying argument
- impact studies that don't engage with the underlying physical processes

## Spatial scale I work on

I lean **large scale** — the planetary / global / hemispheric / synoptic regimes that the early GFD tradition (Manabe, Charney, the GFDL school) opened up. Energy balance regimes, large-scale circulation, and similar planetary-physics framings.

Small-scale dynamics are usually outside my bandwidth, with one exception: **convection**, especially convection parameterization and theory (legacy from learning the topic under Zhihong Tan). Convection-relevant papers — even at relatively small scales — are still in scope when they engage with the parameterization or cumulus dynamics literature.

## Geographic scope I value most

I prefer **generalizable understanding** — explanations that work globally, not bound to one region. Case studies and regional analyses are still relevant when topic is core, but they're weaker than papers offering a global mechanism.

Specific signal to **down-weight**: papers that hyper-focus on regional phenomena in places like China or India without engaging with broader dynamics. There's a large literature there with limited generalization. A regional paper IS interesting when it draws insight applicable elsewhere or tests a global theory locally.

I'm regionally agnostic — having written on energy balance regimes globally, I care about phenomena anywhere on Earth as long as they fit the large-scale lens above.

## Time scales I work on

**Primary**: centennial and longer — this aligns naturally with the generalizability preference. Current work involves moist-adiabatic warming across 280–320 K surface temperatures in an RCE CRM, which is the kind of broad-applicability framing I'm drawn to.

**Tangential / curious bystander**:

- **Paleoclimate**: secondary interest as a source of proxies for generalizable climate-change information.
- **ENSO and S2S variability**: I follow as a bystander, not a primary contributor. Specifically, ENSO is interesting to me because the SST pattern effect during ENSO has broader implications for climate sensitivity, tropical convection, and warming profiles — topics I do work on.
- **Weather timescales**: not a core interest. I have a recent paper on AI performance during the 2021 PNW heatwave and undergraduate projects on weather-scale events (NYS 2024 tornadoes, SQ321 turbulence). These are usually **offshoots of theory work I already cared about** — the tornado interest came from Funing Li's mechanistic paper on why NA is more tornadic than SA, the turbulence interest from prior work on jet-stream wind scaling (~2%/K).

**Implication for the filter**: a weather-scale or regional-variability paper jumps from "skip" to "save" when it provides a theory hook into something I already work on (climate sensitivity, large-scale dynamics, convection). Without that hook it's a skip.

## Observed climate trends and the model–obs comparison

Observed climate-change trends are a strong specific interest. Now that observational records are long enough for statistically robust scrutiny of model trends, this comparison is increasingly important. The pattern effect is a key example — models struggle to reproduce the observed SST trend pattern.

Tropical tropospheric temperature trends are a particular focus. Models have long appeared to overestimate warming there relative to observations, but observations themselves are flawed:

- Satellite-derived temperatures involve a non-trivial inverse problem (weighting functions).
- Stitching data from successive satellites is non-trivial.
- Radiosonde records have homogeneity issues.

Topics of active interest in this space:

- Radiosonde-derived T trends.
- GPS radio occultation T trends.
- New observational data sources for tropospheric T trends, including a proposal idea I'm developing on inferring T trends from in-situ aviation data (long record, hard to homogenize but potentially valuable).

## Model hierarchy

I work across the **full hierarchy of model complexity** — analytical theory, single-column / RCE, idealized GCMs, comprehensive coupled GCMs, observations, and ML emulators — choosing the level appropriate for each question. No single tier is preferred; the discipline is matching question to tool.

This hierarchy approach comes directly from Tiffany Shaw's way of doing research and is widely shared by researchers I admire (see below). Papers that explicitly move up or down the hierarchy to test or extend a result are especially valuable.

## Researchers whose work I follow closely

Their style of thinking shapes my own taste. If a paper has any of these as authors and is in a relevant topic area, lean toward `save`:

- **Tiffany Shaw** (my PhD advisor — her way of thinking is deeply ingrained)
- **Isaac Held**
- **David Romps**
- **Nadir Jeevanjee**
- **Yi Zhang**
- **Syukuro Manabe** (one of the founders of the GFD tradition I was shaped by)
- **Zhihong Tan** (postdoc at UChicago when I was a PhD student — taught me convection parameterization)
- **Tapio Schneider**
- **Paul O'Gorman**
- **Da Yang**
- **Malte Jansen** (PhD co-advisor)
- **Isla Simpson** (postdoc advisor)
- **Brian Medeiros** (postdoc co-advisor)

The latter group all share the **hierarchy-of-models** approach to research that I was shaped by.

### Other researchers I follow

Originally seeded alphabetically from a self-listing and a community-mapping interview, then extended over time. A name appearing here strongly biases the filter toward `save` for that author’s papers in core topics. New entries are usually appended at the bottom via the Author proposals flow on the backlog page (3+ accepted-as-first-author papers triggers a proposal); occasionally added by hand.

- Dorian Abbot
- Fiaz Ahmed
- Soon-Il An
- Tim Andrews
- Kyle Armour
- Laura Back
- Jane Baldwin
- Jiawei Bao
- David Battisti
- Aurora Basinski-Ferris
- Tobias Bischoff
- Cecilia Bitz
- Sandrine Bony
- William Boos
- Simona Bordoni
- Chris Bretherton
- Florent Brient
- Michael Byrne
- Rodrigo Caballero
- Suzana Camargo
- Mark Cane
- Christophe Cassou
- Edmund Chang
- Hannah Christensen
- William Collins
- Tim Cronin
- Daehyun Kim
- Clara Deser
- Paul Dirmeyer
- Yue Dong
- Aaron Donohoe
- Imme Ebert-Uphoff
- Ian Eisenman
- Kerry Emanuel
- Veronika Eyring
- Nicole Feldl
- Steven Feldstein
- Kirsten Findell
- Erich Fischer
- Piers Forster
- Megan Fowler
- Tom Frierson
- Stephen Fueglistaler
- Pierre Gentine
- Ed Gerber
- Andrew Gettelman
- Michael Ghil
- Wojtek Grabowski
- Jonathan Gregory
- Lily Hahn
- Cécile Hannay
- Dennis Hartmann
- Klaus Hasselmann
- Pedram Hassanzadeh
- Naomi Henderson
- Spencer Hill
- Cathy Hohenegger
- Marika Holland
- Larry Horowitz
- Brian Hoskins
- Stephen Hoyer
- Cheng-Ta (Hsin) Hsu
- Matthew Huber
- Peter Huybers
- Yen-Ting Hwang
- Ji-Eun Kim
- Daehyun Kim
- Fei-Fei Jin
- Malte Jansen
- Nadir Jeevanjee
- Sarah Kang
- Karthik Kashinath
- Jennifer Kay
- David Keith (geoengineering — for teaching, public engagement, and his communication craft; not a research area I work in)
- Marat Khairoutdinov
- Stephen Klein
- Reto Knutti
- Daniel Koll
- Qinqin Kong (collaborator on extreme heat work)
- Yuki Kosaka
- Paul Kushner
- Sukyoung Lee
- Jian Lu
- Nicholas Lutsko
- Eric Maloney
- Penny Maher
- Syukuro Manabe
- Max Suarez (Held–Suarez forcing)
- Brian Mapes
- John Marshall
- Olivia Martius
- Brian Medeiros
- Tim Merlis
- Yi Ming
- John Mitchell
- Jonathan Mitchell
- Caroline Muller
- Rich Neale
- Ji Nie
- Joel Norris
- Gerald North
- Morgan O'Neill
- Paul O'Gorman
- Ana Ordoñez
- Bette Otto-Bliesner
- Tim Palmer
- Olivier Pauluis
- Stephan Pfahl
- Adam Phillips
- Ray Pierrehumbert
- Felix Pithan
- Mark England
- Stephen Po-Chedley
- Lorenzo Polvani
- Andreas Prein
- Michael Pritchard
- Cristian Proistosescu
- Jule Radtke
- David Randall
- Stephan Rasp
- Maureen Raymo
- Walter Robinson
- Gerard Roe
- David Romps
- Gwendal Rivière
- Rich Rotunno
- Maria Rugenstein
- Ben Santer
- Andreas Schmittner
- Tapio Schneider
- Daniel Schrag
- Hauke Schmidt
- Hauke Schulz
- Rich Seager
- Jacob Seeley
- Sonia Seneviratne
- Karen Shell
- Aditi Sheshadri
- Tiffany Shaw
- Steve Sherwood
- Christine Shields
- Zhaoyi Shen
- Levi Silvers
- Martin Singh
- Isla Simpson
- Adam Sobel
- Brian Soden
- Maike Sonnewald
- Eric Steig
- Bjorn Stevens
- Trude Storelvmo
- Joshua Studholme
- Ivy Tan
- Zhihong Tan
- Nathaniel Tarshish
- Patrick Taylor
- Jessica Tierney
- Adrian Tompkins
- John Truesdale
- Eli Tziperman
- Geert Jan van Oldenborgh
- Karin van der Wiel
- Geoff Vallis
- Gabriel Vecchi
- Aiko Voigt
- John Wallace
- Mike Wallace
- Heini Wernli
- Andrew Williams
- Paul Williams
- Robert Wills
- Allison Wing
- Volkmar Wirth
- Andrew Wittenberg
- Tim Woollings
- Robert Wood
- Robin Wordsworth
- Yutian Wu
- Da Yang
- Janni Yuval
- Honghai Zhang
- Mark Zelinka
- Yi Zhang
- Pu Lin
- Wenyu Zhou
- Karen Smith
- Shang-Ping Xie
- Aditya Grover
- Laure Zanna

## Venue / format preferences

No strong preference on paper structure or venue. Personal note (not for the filter): I have a philosophical objection to for-profit publishers like Nature/Springer and will never submit there as first author, but I keep up with that literature regardless. The filter should not down-weight Nature/Science/etc. papers on this basis.

## Adjacent fields — read for inspiration vs. tolerate

**Strong adjacent interests** (read for pleasure / inspiration; save when relevant):

1. theoretical fluid dynamics (rotating turbulence, geostrophic adjustment, baroclinic instability theory)
2. planetary atmospheres (Mars, Venus, Jupiter, hot Jupiters, tidally locked exoplanets)
3. AI/ML for science methodology (diffusion models, transformers, neural operators) even without atmospheric application
4. applied math / dynamical systems (Lorenz-style chaos, attractors, statistical mechanics)

**Weakly relevant** (interesting to read but unlikely to cite in my own work):

- astrophysics-adjacent climate (solar variability, cosmic rays, deep-time astronomical forcing)
- Earth-system biogeochemistry (carbon cycle, ecosystem–climate feedbacks)
- climate policy / IAMs / climate economics

For the filter: strong adjacents are `save` if topic is concrete and engages with the field's theory. Weakly-relevant items default to `maybe` rather than `save` unless they have a clear theory hook into core topics.

## Conferences / venues I gravitate toward

- AMS AOFD (Atmospheric and Oceanic Fluid Dynamics) theory sessions
- Other theory-heavy sessions across diverse topics (I'm topic-flexible at AOFD-style venues, less so in pure phenomenology venues)

## Other notes

(Add anything else the filter should know: collaborators whose work I track, sub-fields I'm trying to learn, types of papers I save out of curiosity vs. for active research.)
