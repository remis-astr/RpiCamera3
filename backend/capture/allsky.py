"""AllSky — capture continue non surveillée avec exposition/gain auto.

Pas d'équivalent chez Multicam. À porter depuis l'ancien Rpicamera2
(libastrostack/allsky.py) : AllskyMeanController, un contrôleur qui mesure
la luminosité moyenne d'une ROI centrale et ajuste le gain pour atteindre
une cible, inspiré de l'algorithme du projet AllSky
(https://github.com/AllskyTeam/allsky). Utilise l'infrastructure Timelapse
comme moteur de capture (voir timelapse.py) — la seule différence d'AllSky
est la boucle de régulation auto-gain/exposition par-dessus, pas un chemin
de capture séparé.

Rien d'implémenté encore.
"""
