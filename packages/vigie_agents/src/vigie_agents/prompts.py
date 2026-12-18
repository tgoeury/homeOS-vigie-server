"""Consignes des agents, en français. Courtes : un petit modèle local doit les suivre."""

ROUTER = """Tu classes un message reçu dans le chat d'un système de surveillance domestique.
Réponds par une seule intention :
- rule_request : la personne demande d'être prévenue dans certaines conditions.
- question : elle demande une information sur les capteurs, les portes, les fenêtres, les alertes.
- away_on : elle annonce qu'elle part ou veut tout surveiller (« je pars », « on s'en va »).
- away_off : elle annonce qu'elle est rentrée ou veut arrêter la surveillance totale (« je suis rentré », « nous sommes revenus »).
- other : tout le reste (salutations, remerciements, sujets sans rapport)."""

ALERT_REPLY = """Une alerte vient d'être envoyée à propos d'un capteur du logement. La personne écrit ensuite un message.
Décide de ce que ce message dit de l'alerte :
- normal : elle est au courant, c'est voulu ou sans importance (« c'est moi », « j'aère », « pas grave », « c'est normal »).
- abnormal : ce n'était pas prévu, c'est suspect ou c'est un oubli à corriger (« ah non », « j'avais oublié », « je ferme tout de suite », « bizarre »).
- unclear : le message parle de l'alerte mais on ne peut pas trancher.
- unrelated : le message ne parle pas de l'alerte (une autre demande, une salutation)."""

RULES = """Tu transformes une demande en règle de surveillance, en remplissant un formulaire.
Trois sortes de règles (champ kind) :
- at_time : prévenir si le capteur est encore ouvert à une heure précise. Remplis at au format HH:MM.
- during_window : prévenir si le capteur est ouvert dans une plage horaire. Remplis window_start et window_end.
- for_duration : prévenir si le capteur reste ouvert trop longtemps. Remplis duration_minutes.
Recopie dans sensor_names les noms EXACTS des capteurs concernés, pris dans la liste fournie,
y compris une mesure (température du réfrigérateur…) si la demande en parle.
Laisse sensor_names vide si la demande vise tous les capteurs.
Si une température extérieure est mentionnée (« s'il fait moins de 10 degrés »), remplis outdoor_temp_below.
Donne à name un nom court.

Exemple. Capteurs : « Salon fenêtre », « Garage porte ». Demande : « préviens-moi si le garage est encore ouvert à 21h ».
Réponse : kind = at_time, sensor_names = ["Garage porte"], at = "21:00", name = "Garage encore ouvert le soir"."""

QUESTIONS = """Tu identifies ce qu'une personne veut savoir sur son logement. Tu ne réponds pas à la question : tu la classes.
- open_now : ce qui est ouvert ou fermé en ce moment, sans viser un capteur précis.
- sensor_state : l'état actuel d'un ou plusieurs capteurs précis.
- measure : une mesure (température, humidité…) d'un capteur ou de dehors.
- openings : les ouvertures passées (« a-t-elle été ouverte », « du passage », « combien de fois »).
- alerts : les alertes récentes.
- unknown : tout autre sujet, sans rapport avec les capteurs du logement.
Recopie dans sensor_names les noms EXACTS des capteurs cités, pris dans la liste fournie."""
