# napari-metamorph-stitch

Plugin [napari](https://napari.org) pour assembler (stitcher) des acquisitions
MetaMorph multi-positions (« Scan Slide », fichiers `.scan` / `.nd` + TIF MetaSeries),
y compris les piles Z multicanaux.

## Installation

### Option 1 – environnement isolé reproductible (recommandé)

Prérequis : Python ≥ 3.10 (testé avec 3.14) et git.

```powershell
git clone https://github.com/Jeremie-BIC/napari-metamorph-stitch.git
cd napari-metamorph-stitch
.\install.ps1
```

`install.ps1` :
- choisit un Python ≥ 3.10 classique (refuse les versions « free-threaded » 3.13t/3.14t,
  incompatibles avec Qt) — ou `-Python C:\chemin\python.exe` pour l'imposer ;
- crée un environnement `.venv` dans le dossier et y installe les versions testées
  (`requirements.lock.txt`), ou les dernières avec `-Latest` ;
- crée un raccourci **napari MetaMorph** sur le Bureau (`-NoShortcut` pour l'éviter ;
  `.\create_shortcut.ps1` pour le recréer).

Lancer ensuite napari : raccourci du Bureau, ou double-clic sur `lancer_napari.bat`.
En cas de problème au démarrage via le raccourci, voir `napari_launch.log`.

> Si PowerShell refuse d'exécuter le script :
> `powershell -ExecutionPolicy Bypass -File .\install.ps1`

### Option 2 – dans un Python / environnement existant

```powershell
pip install git+https://github.com/Jeremie-BIC/napari-metamorph-stitch.git
```

## Utilisation

- napari → menu **Plugins → MetaMorph Stitcher** : choisir le `.scan`/`.nd`,
  cliquer **Assembler**, puis éventuellement **Exporter en OME-TIFF…**
- Ou glisser-déposer le `.scan`/`.nd` dans napari (paramètres par défaut).

Options du panneau :

| Option | Rôle |
|---|---|
| Orientation platine | correspondance axes platine → image (Auto = détection sur les recouvrements) |
| Recaler sur les recouvrements | affine les positions de platine par corrélation d'images |
| Canal de recalage | canal utilisé pour le recalage (le plus structuré est le meilleur) |
| Pas en Z pour la MIP | n'utilise qu'un plan sur N pour la projection de recalage (plus rapide) |
| Fusion | `linear` (fondu), `average`, `max`, `overwrite` |
| Résultat | pile 3D paresseuse (calculée plan par plan) ou MIP 2D |

## Principe

1. Positions de platine lues dans chaque TIF (`stage-position-x/y`, µm) et converties
   en pixels (`spatial-calibration-x`). Avec MetaMorph + platine Leica, l'axe X est inversé.
2. Recalage des paires de tuiles voisines (corrélation de phase + NCC) sur la MIP du
   canal choisi ; les liens peu fiables (NCC < 0,3) sont rejetés.
3. Correction platine → caméra (petite rotation / échelle) apprise sur les bons liens,
   puis optimisation globale par moindres carrés. Les tuiles vides restent bien placées.
4. Fusion avec pondération linéaire, plan par plan, à la demande (dask).
5. Export OME-TIFF (BigTIFF, CZYX) avec la calibration en µm.

La position « Overview » (calibration différente) est ignorée automatiquement.

## Licence

BSD-3-Clause
