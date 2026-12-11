# Terraform State Recovery Utility (`tf-state-recover`)

Utilitaire autonome pour **reconstruire et regénérer un fichier `terraform.tfstate`** directement à partir du code Terraform (`.tf`), en cas de perte d'accès à **HCP Terraform (Terraform Cloud)** ou à un backend distant.

---

## 🎯 Problématique

Lorsque l'accès à HCP Terraform (ou à un backend remote) est perdu, l'infrastructure cloud existe toujours, et le code `.tf` est toujours présent dans votre dépôt Git, mais Terraform ne peut plus faire le lien sans fichier d'état (`.tfstate`).

Pour reconstruire le fichier d'état sans détruire ni recréer l'infrastructure :
1. Il faut **détacher le backend HCP TF** et basculer temporairement sur un backend local.
2. Il faut **scanner tous les blocs `resource`** dans le code.
3. Il faut **résoudre les identifiants réels des ressources cloud** (noms de buckets, rôles IAM, VPC IDs, Security Groups, RG Azure, buckets GCP, etc.).
4. Il faut **générer les blocs déclaratifs `import {}`** (Terraform >= 1.5) ou un script d'import CLI (`terraform import`).
5. Il faut **exécuter l'importation** pour repeupler le `terraform.tfstate`.

---

## 🚀 Fonctionnalités de l'outil

- **Détection & Résolution intelligente d'identifiants (Heuristiques)** : Support intégré pour AWS, Azure (azurerm), Google Cloud (GCP), HashiCorp Vault, Kubernetes, GitHub, TFE, etc.
- **Résolution de variables** : Prend en compte les fichiers `terraform.tfvars`, `*.auto.tfvars`, `*.json` et les valeurs par défaut des variables.
- **Génération moderne (Terraform >= 1.5.0)** : Génère un fichier `imports.tf` avec les blocs natifs `import { to = ... id = ... }`.
- **Génération legacy CLI** : Génère un script bash `import_script.sh` contenant les commandes `terraform import <addr> <id>`.
- **Détachement automatique de HCP Terraform** : Commente proprement les blocs `cloud { ... }` ou `backend "remote" { ... }` en créant une sauvegarde `.bak_hcp`.
- **Zéro dépendance externe** : Fonctionne avec Python 3 standard (aucun `pip install` requis).

---

## 📋 Guide d'utilisation étape par étape

### Étape 1 : Détacher le backend HCP Terraform
Désactivez la configuration du backend cloud pour permettre à Terraform d'initialiser un backend local :
```bash
./tf_state_recover.py -d /chemin/vers/votre/code/tf --detach-hcp
```

### Étape 2 : Initialiser le backend local
Allez dans votre répertoire de code Terraform et initialisez les providers :
```bash
cd /chemin/vers/votre/code/tf
terraform init
```

### Étape 3 : Scanner le code et générer le fichier d'import
Générez le fichier déclaratif `imports.tf` :
```bash
/chemin/vers/recover_state/tf_state_recover.py -d . --generate-imports
```
*(Optionnel : ajoutez `-r` si vous avez des sous-dossiers/modules).*

### Étape 4 : Vérifier et ajuster les IDs
Ouvrez le fichier `imports.tf` généré.
- Les ressources avec des noms explicites sont résolues automatiquement (`✓ RESOLVED`).
- Pour certaines ressources qui utilisent des IDs générés par le cloud (comme les VPC IDs AWS générés automatiquement `vpc-xxx` s'ils ne sont pas spécifiés dans les tags/noms), confirmez la valeur de `id`.

### Étape 5 : Exécuter l'import et régénérer le State
Lancez un plan pour prévisualiser les importations :
```bash
terraform plan
```
Terraform va afficher :
```text
Plan: 6 to import, 0 to add, 0 to change, 0 to destroy.
```

Appliquez pour écrire le fichier d'état local `terraform.tfstate` :
```bash
terraform apply
```

### Étape 6 : Nettoyage et vérification finale
1. Supprimez le fichier temporaire `imports.tf` :
```bash
rm imports.tf
```

2. Lancez un plan de contrôle :
```bash
terraform plan
```
> Le plan doit afficher : **`No changes. Your infrastructure matches the configuration.`**

3. Vous pouvez désormais migrer votre `terraform.tfstate` vers un nouveau backend (S3 backend avec verrou DynamoDB, GCS, Azure Blob, ou un nouvel espace HCP TF) en configurant le nouveau bloc `backend`.

---

## 🛠️ Options de la ligne de commande

```text
usage: tf_state_recover.py [-h] [-d DIR] [-r] [--detach-hcp] [--generate-imports]
                           [--generate-script] [--list] [-o OUTPUT] [--auto-apply]

Options:
  -d DIR, --dir DIR     Répertoire contenant les fichiers .tf (défaut: répertoire courant)
  -r, --recursive       Scanner les sous-dossiers récursivement
  --detach-hcp          Commenter les blocs cloud / remote backend pour le recovery local
  --generate-imports    Générer le fichier imports.tf (Terraform 1.5+ blocs déclaratifs)
  --generate-script     Générer import_script.sh (Commandes terraform import CLI)
  --list                Lister toutes les ressources détectées et leurs IDs
  -o OUTPUT, --output   Fichier de sortie personnalisé
  --auto-apply          Exécuter le cycle guidé complet (init, imports, plan, apply)
```

---

## 🧪 Exemple de test inclus

Un dossier d'exemple est fourni dans `test_fixture/`. Vous pouvez tester l'outil immédiatement :
```bash
./tf_state_recover.py -d test_fixture --list
./tf_state_recover.py -d test_fixture --generate-imports
```
