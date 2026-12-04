# Exploitation de Totinda Backend

## Secrets requis

Copier `.env.example` vers `.env`, puis fournir des valeurs uniques via le gestionnaire de secrets de production. Ne jamais réutiliser les anciennes valeurs présentes dans l'historique Git.

À chaque exposition suspectée, révoquer puis remplacer immédiatement : `SECRET_KEY`, les mots de passe MySQL/SMTP, les clés AWS, PayPal et Stripe, `FLOWER_BASIC_AUTH` et `NEXTAUTH_SECRET` côté frontend. Une rotation de `SECRET_KEY` invalide les sessions et jetons signés existants.

## Déploiement

```sh
docker compose build
docker compose run --rm web python manage.py migrate
docker compose run --rm web python manage.py collectstatic --noinput
docker compose up -d
```

Les interfaces d'exploitation ne sont pas publiques. Elles sont activées explicitement et liées à localhost :

```sh
docker compose --profile tools up -d phpmyadmin flower
```

## Vérifications

```sh
env/bin/python manage.py test --settings=project.settings_test
env/bin/python manage.py check --deploy
docker compose config --quiet
```

## Sauvegarde et restauration MySQL

Stocker les sauvegardes chiffrées dans un espace privé avec une politique de rétention ; aucun dump ne doit être ajouté au dépôt.

```sh
docker compose exec -T db mysqldump -u root -p totinda > /chemin/prive/totinda.sql
docker compose exec -T db mysql -u root -p totinda < /chemin/prive/totinda.sql
```

Tester régulièrement la restauration sur une base isolée avant de considérer une sauvegarde comme valide.

## Partenaires de l’écosystème (page d’accueil)

La migration `appstage/0028_partner` crée le catalogue des logos de la section
« Notre écosystème — Ils avancent avec Totinda ». L’appliquer via la procédure
de migration habituelle lors d’une livraison autorisée, avant d’utiliser cette
rubrique dans l’admin. Aucune donnée partenaire n’est préchargée.

Dans Django admin, ouvrir **Partenaires de l’écosystème** puis **Ajouter** :
nom du partenaire (également texte alternatif), logo image obligatoire (5 Mo
maximum), ordre d’affichage (les plus petits en premier), et case **Afficher
sur le site**. Les permissions Django d’ajout, modification, consultation et
suppression s’appliquent. Décocher la case masque un logo sans supprimer sa fiche;
supprimer une fiche la retire de la liste publique. Comme pour les ImageField
Django standards, cette suppression ne purge pas physiquement l’ancien fichier
du stockage; sa rétention/purge relève de l’exploitation.

L’API publique `GET /api/partners/` expose uniquement `id`, `name`, `image` des
partenaires actifs, triés par ordre puis identifiant, sans pagination; elle ne
permet aucune écriture. Le frontend actualise la liste au chargement, au retour
sur l’onglet et toutes les 60 secondes tant que la page reste visible. Si aucun
partenaire actif n’est disponible ou si la lecture échoue, la section est masquée.
Les anciens logos fixes doivent être ajoutés dans l’admin si leur affichage est
souhaité. Le stockage média configuré doit servir les images aux visiteurs.

## Gestion des équipes entreprise

Dans l’espace web, ouvrir **Paramètres → Équipe** depuis un compte
administrateur de l’entreprise. L’administrateur peut inviter un membre par
e-mail, modifier son rôle, suspendre ou réactiver son accès et révoquer une
invitation en attente. Le lien d’invitation est utilisable une seule fois
pendant sept jours. Le destinataire crée son compte avec l’adresse invitée
ou se connecte avec cette adresse s’il possède déjà un compte entreprise.
Un compte étudiant ou école ne change pas de type par invitation.

Les administrateurs gèrent aussi les paramètres entreprise et la facturation.
Les gestionnaires RH publient dans le quota commun, traitent les candidatures
et gèrent les stages. Depuis **Suivi des stages**, un administrateur ou un
gestionnaire RH choisit un superviseur actif de son équipe. Le superviseur
voit uniquement les stages qui lui sont attribués, valide leurs rapports et
renseigne leurs évaluations. Le rôle **Consultation** donne accès aux offres
en lecture. Le dernier administrateur utilisable reste nécessaire pour
administrer l’équipe.

Les migrations `0029_company_team` et `0030_initialize_company_teams`
ajoutent les invitations et la relation entre le stage et son superviseur.
Les fiches existantes conservent le nom et l’adresse du superviseur.
La migration active la gestion d’équipe pour une entreprise dont l’unique
membre actif éligible possède déjà le rôle administrateur ou RH et une seule
adhésion active. Elle donne à ce membre le rôle administrateur. Pour les autres
entreprises, vérifier l’identité du responsable et les rattachements dans
**Company users**, désigner un administrateur actif, puis activer
**Team verified** sur la fiche **Companies**.

L’envoi des invitations utilise le worker Celery et le SMTP configuré.
`PUBLIC_SITE_URL` doit pointer vers le site web correspondant, où le lien
ouvre `/invitation-entreprise`. Après livraison des migrations, du backend,
du worker et du web en préproduction, vérifier sur une entreprise de test
la réception et l’acceptation d’une invitation ainsi que l’accès cloisonné
du superviseur. Une nouvelle invitation à une même adresse remplace le lien
précédemment envoyé tant qu’il est en attente.

## Inscription des établissements

Un établissement dépose sa demande sur `/register/school` avec son NIF et son
RCCM, ou son arrêté de création ou d’agrément. Une alerte est envoyée à
`REVIEW_ALERT_EMAIL` (par défaut `contact@totinda.com`). Aucun compte
n’existe avant la validation.

Dans l’admin, ouvrir **Demandes d’inscription école**, contrôler les pièces,
puis choisir la décision. Pour un nom saisi manuellement, chercher d’abord
l’établissement dans le catalogue ; s’il n’y figure pas, la validation l’ajoute.
Un refus exige un motif, transmis au demandeur. Le lien d’activation est
valable sept jours ; l’action **Renvoyer le lien d’activation** le remplace.

Les pièces sont conservées en base de données, et donc dans ses sauvegardes,
car les fichiers du stockage média ont des URL non signées. La migration
`0031_school_registration` ajoute deux tables sans modifier les existantes.
Livrer dans cet ordre : migration, backend et worker Celery, puis web.

## Suivi des étudiants par l’établissement

L’établissement voit les étudiants qui l’ont déclaré depuis le catalogue :
coordonnées, candidatures et réponses, stages, rapports remis, évaluations et
attestations. Il ne voit ni le CV, ni les lettres, ni les rapports en brouillon.
Un nom d’école saisi librement ne donne accès à aucun établissement.

Les rôles `admin` et `editor` confirment ou refusent un rattachement ; `viewer`
consulte. Une confirmation s’affiche aux recruteurs. Un refus ferme le dossier à
l’établissement, sans effet sur les candidatures, et peut être annulé. La
migration `0032_student_school_affiliation` ajoute une table, sans reprise de
données : sans décision, un rattachement est à confirmer.

## Recommandations d’étudiants

Depuis le dossier d’un étudiant, un membre `admin` ou `editor` de l’école le
recommande pour une offre ouverte, ou soutient une candidature en attente.
L’étudiant est prévenu par e-mail ; l’entreprise ne voit une recommandation
qu’avec une candidature. L’étudiant peut la retirer depuis **Mes candidatures**.

L’origine compare les dates : recommandé avant de postuler, soutenu après, ou
venu seul. Les candidatures envoyées depuis le mobile sont rapprochées de la
même façon. Aucune notification interne n’est créée, car l’application mobile
publiée n’accepte pas de nouveau type. La migration `0033_school_recommendation`
ajoute une table.

## Vérification des entreprises

Un administrateur d’entreprise envoie son RCCM et son NIF depuis **Paramètres →
Vérification**. La démarche est facultative et ne bloque aucune fonction. Une
alerte part à `REVIEW_ALERT_EMAIL`. Dans l’admin, ouvrir **Vérifications
d’entreprise**, contrôler les pièces et décider. Un refus ou le retrait d’un
badge exige un motif, transmis à l’entreprise.

Le badge « Entreprise vérifiée » porte sur le nom contrôlé : il disparaît si
l’entreprise change de nom. Il est distinct du champ **Team verified**, qui
autorise la gestion d’équipe. La migration `0034_company_verification` ajoute
deux tables.
